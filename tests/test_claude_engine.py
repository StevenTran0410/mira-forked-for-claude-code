from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from mira.claude_code.settings import engine_for
from mira.config import MiraConfig
from mira.exceptions import LLMError, UsageLimitError
from mira.platforms.handlers import build_engine
from mira.platforms.review_jobs import run_job
from tests.checkout_fakes import entry
from tests.claude_engine_fakes import Rig, answer, finding, verdict
from tests.review_fakes import URL, check, make_db, make_info, make_llm


@pytest.fixture
def db(tmp_path, monkeypatch):
    return make_db(tmp_path, monkeypatch)


@pytest.fixture
def rig(db, fake_claude, tmp_path, monkeypatch):
    return Rig(fake_claude, tmp_path, monkeypatch)


def posted(provider) -> list[str]:
    if not provider.post_review.await_args:
        return []
    return [c.title for c in provider.post_review.await_args.args[1].comments]


async def run(rig, provider, engine):
    return await run_job(
        provider,
        platform="github",
        owner="acme",
        repo="app",
        number=1,
        pr_url=URL,
        bot_name="my-bot",
        make_engine=lambda: engine,
    )


def job(db):
    return db.list_review_jobs()[0][0]


async def test_only_confirmed_findings_are_posted(rig, db):
    comments = [
        finding(title="Real"),
        finding(title="Wrong", line=2, existing_code="second = 2", category="performance"),
        finding(title="Unsure", line=2, existing_code="second = 2", category="configuration"),
    ]
    rig.fake.set(
        "ok_structured",
        structured=answer(comments, [verdict(0), verdict(1, "rejected"), verdict(2, "uncertain")]),
    )
    provider, llm = rig.provider(), make_llm()
    result = await run(rig, provider, rig.engine(provider, llm, security_pass=True))

    assert posted(provider) == ["Real"]
    assert [c.title for c in result.unverified_findings] == ["Unsure"]
    verdicts = [a["verdict"] for a in result.audit if a["stage"] == "verify"]
    assert sorted(verdicts) == ["confirmed", "rejected", "uncertain"]
    # Claude Code did the review and the security work; the configured model did not.
    llm.review.assert_not_awaited()
    llm.complete_with_tools.assert_not_called()
    assert len(rig.fake.calls()) == 2
    assert len(rig.downloads) == 1 and rig.left_over() == []
    row = job(db)
    assert (row.state, row.engine) == ("completed", "claude_code")
    # Both Claude calls plus the walkthrough-side provider.
    assert row.model_calls == 3 and row.input_tokens == 30


async def test_no_findings_means_no_verify(rig):
    rig.fake.set("ok_structured", structured=answer([]))
    provider = rig.provider()
    await rig.engine(provider).review_pr(URL)
    assert len(rig.fake.calls()) == 1 and posted(provider) == []


@pytest.mark.parametrize("scenarios", [("session_limit",), ("ok_structured", "session_limit")])
async def test_usage_limit_pauses_and_posts_nothing(rig, db, scenarios):
    rig.fake.set(*scenarios, structured=answer())
    provider = rig.provider()
    await run(rig, provider, rig.engine(provider))

    assert job(db).state == "paused" and job(db).reason_code == "usage_limit"
    assert posted(provider) == [] and check(provider)[0] == "neutral"
    assert rig.left_over() == []
    # The pause is shared: nothing else starts a process.
    calls = len(rig.fake.calls())
    with pytest.raises(UsageLimitError):
        await rig.engine(provider).review_pr(URL)
    assert len(rig.fake.calls()) == calls


@pytest.mark.parametrize("scenarios", [("ok_structured", "garbage"), ("not_logged_in",)])
async def test_a_failed_review_or_verify_is_visible(rig, db, scenarios):
    rig.fake.set(*scenarios, structured=answer())
    provider = rig.provider()
    await run(rig, provider, rig.engine(provider))

    assert job(db).state == "failed" and job(db).reason_code.startswith("claude_")
    assert posted(provider) == [] and check(provider)[0] == "failure"
    assert "Review failed" in provider.comments[0]
    assert rig.left_over() == []


async def test_checkout_is_removed_on_cancel(rig):
    provider = rig.provider()
    engine = rig.engine(provider)
    engine.claude_reviewer.review = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await engine.review_pr(URL)
    assert len(rig.downloads) == 1 and rig.left_over() == []


@pytest.mark.parametrize("platform", ["gitlab", "forgejo", "bitbucket"])
async def test_other_platforms_fail_visibly(rig, platform):
    provider = rig.provider(info=make_info(platform=platform))
    with pytest.raises(LLMError) as error:
        await rig.engine(provider).review_pr(URL)
    assert error.value.code == "claude_engine_unsupported"
    assert rig.fake.calls() == [] and rig.downloads == []


async def test_a_diff_without_a_pull_request_fails_visibly(rig):
    engine = rig.engine(None)
    with pytest.raises(LLMError) as error:
        await engine.review_diff("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")
    assert error.value.code == "claude_engine_unsupported"


def test_engine_is_chosen_per_repo(db):
    config = MiraConfig()
    assert build_engine(None, "bot", config=config, repo=("acme", "app", "github")).engine_name == (
        "builtin"
    )
    db.set_repo_review_engine("acme", "app", "claude_code")
    assert db.get_repo("acme", "app").review_engine == "claude_code"
    engine = build_engine(None, "bot", config=config, repo=("acme", "app", "github"))
    assert engine.engine_name == "claude_code"

    config.review.engine = "claude_code"
    db.set_repo_review_engine("acme", "app", "builtin")
    engine = build_engine(None, "bot", config=config, repo=("acme", "app", "github"))
    assert engine.engine_name == "builtin" and engine_for(config) == "claude_code"
    with pytest.raises(ValueError):
        db.set_repo_review_engine("acme", "app", "other")


def test_engine_column_is_added_to_an_existing_database(tmp_path):
    from mira.dashboard.db import AppDatabase

    url = str(tmp_path / "old.db")
    old = AppDatabase(url=url, admin_password="synthetic")
    old.register_repo("acme", "app", 7)
    old._sqlite_conn.execute("ALTER TABLE repos DROP COLUMN review_engine")
    old._sqlite_conn.commit()
    old._sqlite_conn.close()

    again = AppDatabase(url=url, admin_password="synthetic")
    assert again.get_repo("acme", "app").review_engine == ""


def test_engine_column_on_postgres(postgres_url):
    from mira.dashboard.db import AppDatabase

    db = AppDatabase(url=postgres_url, admin_password="synthetic")
    db.register_repo("acme", "app", 7)
    with db._pg_cursor() as cur:
        cur.execute("ALTER TABLE repos DROP COLUMN review_engine")
    db._pg_commit()
    db = AppDatabase(url=postgres_url, admin_password="synthetic")
    db.set_repo_review_engine("acme", "app", "claude_code")
    assert db.get_repo("acme", "app").review_engine == "claude_code"
    assert [r.review_engine for r in db.list_repos()] == ["claude_code"]
    assert [r.platform for r in db.get_repo_any_platform("acme", "app")] == ["github"]


def _twins(tmp_path, fake_claude, monkeypatch, verdicts):
    rig = Rig(
        fake_claude,
        tmp_path,
        monkeypatch,
        files=[entry("app.py", "first = 1\n"), entry("b.py", "first = 1\n")],
    )
    comments = [
        finding(title="Short note", body="Broken.", severity="blocker"),
        finding(path="b.py", title="Other words", body="The clear one.", severity="warning"),
    ]
    fake_claude.set("ok_structured", structured=answer(comments=comments, verdicts=verdicts))
    diff = "".join(
        f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-old = 0\n+first = 1\n"
        for p in ("app.py", "b.py")
    )
    return rig.engine(rig.provider(diff=diff))


async def test_a_defect_reported_twice_is_posted_once(tmp_path, fake_claude, monkeypatch):
    engine = _twins(
        tmp_path,
        fake_claude,
        monkeypatch,
        [verdict(0) | {"duplicate_of": 1}, verdict(1) | {"duplicate_of": None}],
    )

    result = await engine.review_pr(URL)

    [comment] = result.comments
    assert comment.body == "The clear one."
    assert comment.severity.name == "BLOCKER"


@pytest.mark.parametrize(
    "verdicts",
    [
        # Each names the other: neither may vanish.
        [verdict(0) | {"duplicate_of": 1}, verdict(1) | {"duplicate_of": 0}],
        # Proof in different files points at different defects.
        [verdict(0) | {"duplicate_of": 1}, verdict(1, path="b.py")],
        [verdict(0) | {"duplicate_of": 0}, verdict(1)],
        [verdict(0) | {"duplicate_of": 7}, verdict(1)],
    ],
)
async def test_doubtful_duplicates_are_both_posted(tmp_path, fake_claude, monkeypatch, verdicts):
    engine = _twins(tmp_path, fake_claude, monkeypatch, verdicts)

    result = await engine.review_pr(URL)

    assert len(result.comments) == 2


async def test_skipped_files_make_coverage_incomplete(tmp_path, fake_claude, monkeypatch):
    engine = _twins(tmp_path, fake_claude, monkeypatch, [verdict(0)])
    engine.config.filter.max_files = 1

    result = await engine.review_pr(URL)

    assert len(result.skipped_paths) == 1
    assert result.outcome.coverage == "incomplete"
