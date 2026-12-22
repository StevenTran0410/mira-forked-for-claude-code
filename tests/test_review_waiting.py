"""Busy pushes wait, policy skips show on the PR, and job rows follow their repo."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.config import MiraConfig
from mira.core import engine as engine_module
from mira.core.review_status import tracker
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.exceptions import ProviderError, UsageLimitError
from mira.platforms import handlers, review_jobs
from mira.platforms.github import webhook
from mira.platforms.review_jobs import (
    recover_interrupted,
    register_provider_factory,
    report_interrupted,
    resume_once,
    run_job,
)
from mira.platforms.webhook_skips import SkipReason
from tests.review_fakes import (
    URL,
    check,
    make_db,
    make_engine,
    make_info,
    make_provider,
)

HEAD = "a" * 40


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(review_jobs, "_provider_factories", {})
    monkeypatch.setattr("mira.outbound_webhooks.dispatch_event", AsyncMock())
    monkeypatch.setattr(engine_module, "_MERGEABLE_RETRY_DELAY", 0)
    return make_db(tmp_path, monkeypatch)


@pytest.fixture
def provider(db, monkeypatch):
    fake = make_provider()
    register_provider_factory("github", lambda owner, repo: fake)
    monkeypatch.setattr(handlers, "build_engine", lambda p, bot, **_: make_engine(p, bot_name=bot))
    return fake


@pytest.fixture
def busy():
    tracker.start("acme/app", 1, "", URL)
    yield lambda: tracker.complete("acme/app", 1)
    tracker.complete("acme/app", 1)


async def run(provider, **kwargs):
    return await run_job(
        provider,
        platform="github",
        owner="acme",
        repo="app",
        number=1,
        pr_url=URL,
        bot_name="my-bot",
        make_engine=lambda: make_engine(provider),
        **kwargs,
    )


def rows(db):
    return db.list_review_jobs(limit=200)[0]


def add(db, **values):
    return db.create_review_job(
        **{"owner": "acme", "repo": "app", "pr_number": 1, "pr_url": URL, **values}
    )


def due(db, job_id):
    db.update_review_job(job_id, resume_at=1.0)


@pytest.mark.asyncio
async def test_busy_pushes_share_one_waiting_row(db, provider, busy):
    before = time.time()
    await run(provider)
    await run(provider, kind="review_rest")
    await run(provider)

    [job] = rows(db)
    assert (job.state, job.reason_code, job.kind, job.attempts) == ("paused", "busy", "review", 0)
    assert before + 60 <= job.resume_at <= time.time() + 60


@pytest.mark.asyncio
async def test_still_busy_waits_again_without_an_attempt(db, provider, busy):
    await run(provider)
    due(db, rows(db)[0].id)

    assert await resume_once("my-bot") == 1

    [job] = rows(db)
    assert (job.state, job.reason_code, job.attempts) == ("paused", "busy", 0)
    assert job.resume_at > time.time() + 50
    provider.post_review.assert_not_awaited()


@pytest.mark.asyncio
async def test_waiting_job_reviews_the_newest_head(db, provider, busy):
    await run(provider)
    busy()
    db.set_last_reviewed_sha("acme", "app", 1, HEAD)
    provider.get_pr_info.return_value = make_info(head_sha="c" * 40)
    due(db, rows(db)[0].id)

    await resume_once("my-bot")

    [job] = rows(db)
    assert (job.state, job.head_sha) == ("completed", "c" * 40)


@pytest.mark.asyncio
async def test_waiting_job_for_a_covered_head_is_skipped(db, provider, busy):
    await run(provider)
    busy()
    db.set_last_reviewed_sha("acme", "app", 1, HEAD)
    due(db, rows(db)[0].id)

    await resume_once("my-bot")

    [job] = rows(db)
    assert (job.state, job.reason_code) == ("skipped", "already_reviewed")
    provider.post_review.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_command_while_busy_waits(db, provider, busy):
    provider.get_repo_permission = AsyncMock(return_value="write")

    await handlers.run_pr_command(provider, "acme", "app", 1, URL, "review", "alice", "my-bot")

    [job] = rows(db)
    assert (job.state, job.reason_code, job.kind) == ("paused", "busy", "review")


@pytest.mark.asyncio
async def test_review_rest_keeps_a_paused_full_review(db, provider):
    full = add(db, state="paused", resume_at=time.time() + 600)

    await run(provider, kind="review_rest")

    assert db.get_review_job(full.id).state == "paused"


@pytest.mark.asyncio
async def test_a_limit_with_a_past_reset_does_not_spin(db, provider):
    limit = UsageLimitError(resets_at=time.time() - 5, message="limit")
    engine = MagicMock()
    engine.review_pr = AsyncMock(side_effect=limit)
    engine._pr_info = None

    await run_job(
        provider,
        platform="github",
        owner="acme",
        repo="app",
        number=1,
        pr_url=URL,
        bot_name="my-bot",
        make_engine=lambda: engine,
    )

    assert rows(db)[0].resume_at > time.time() + 30


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["closed", "merged"])
async def test_pr_closed_while_paused(db, provider, state):
    provider.get_pr_info.return_value = make_info(state=state)
    job = add(db, state="paused", resume_at=1.0)

    await resume_once("my-bot")

    assert db.get_review_job(job.id).reason_code == "pr_closed"
    provider.post_review.assert_not_awaited()


@pytest.mark.asyncio
async def test_crash_between_claim_and_run(db, provider):
    job = add(db, state="paused", resume_at=1.0)
    assert db.claim_due_paused(time.time())

    recover_interrupted()
    await resume_once("my-bot")

    assert db.get_review_job(job.id).state == "completed"


@pytest.mark.asyncio
async def test_a_job_given_up_after_restarts_is_reported(db, provider):
    job = add(db, state="running", attempts=3)

    recover_interrupted()
    await report_interrupted("my-bot")

    assert db.get_review_job(job.id).state == "failed"
    assert "Review failed" in provider.comments[0]
    assert check(provider)[0] == "failure"


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_threads_sharing_one_database_claim_each_job_once(backend, request, tmp_path):
    url = (
        request.getfixturevalue("postgres_url")
        if backend == "postgres"
        else str(tmp_path / "shared.db")
    )
    db = AppDatabase(url, admin_password="x")
    ids = {add(db, state="paused", resume_at=1.0).id for _ in range(20)}

    def claim(_):
        got = []
        while batch := db.claim_due_paused(2.0, limit=3):
            got += [job.id for job in batch]
        return got

    with ThreadPoolExecutor(6) as pool:
        claimed = [i for batch in pool.map(claim, range(6)) for i in batch]

    assert sorted(i for i in claimed if i in ids) == sorted(ids)


# ── Retry endpoint and filters ──


def admin_client(db):
    app = FastAPI()
    api.register_dashboard(app)
    client = TestClient(app)
    admin = db.create_user("boss", "pw", is_admin=True)
    client.cookies.set("mira_session", db.create_session(admin.id))
    return client


def test_retry_does_not_requeue_a_job_claimed_meanwhile(db, monkeypatch):
    job = add(db, state="paused", resume_at=1.0)
    client = admin_client(db)
    read = db.get_review_job

    def claimed_after_read(job_id):
        found = read(job_id)
        monkeypatch.setattr(db, "get_review_job", read)
        db.claim_due_paused(time.time())
        return found

    monkeypatch.setattr(db, "get_review_job", claimed_after_read)

    assert client.post(f"/api/review-jobs/{job.id}/retry").status_code == 409
    assert read(job.id).state == "running"


@pytest.mark.parametrize("state", ["running", "queued", "completed"])
def test_retry_refuses_the_wrong_state(db, state):
    job = add(db, state=state)
    assert admin_client(db).post(f"/api/review-jobs/{job.id}/retry").status_code == 409


@pytest.mark.parametrize(
    "path",
    [
        "?limit=0",
        "?limit=201",
        "?offset=-1",
        f"?offset={10**30}",
        f"?pr={10**30}",
        f"/{10**30}",
    ],
)
def test_out_of_range_values_are_refused(db, path):
    assert admin_client(db).get(f"/api/review-jobs{path}").status_code == 422


# ── Policy skips on the PR ──


def github_event(action="opened", sender="dev", **pr):
    return {
        "action": action,
        "installation": {"id": 7},
        "sender": {"login": sender},
        "repository": {"full_name": "acme/app", "name": "app", "owner": {"login": "acme"}},
        "pull_request": {
            "number": 1,
            "html_url": URL,
            "head": {"sha": HEAD},
            "base": {"ref": "main"},
            "body": "",
            "labels": [],
            **pr,
        },
    }


async def dispatch(monkeypatch, provider, payload, config=None, event="pull_request"):
    monkeypatch.setattr(webhook, "create_provider", lambda *_: provider)
    monkeypatch.setattr(webhook, "load_config", lambda *_: config or MiraConfig())
    monkeypatch.setattr(webhook, "handle_pr_review_meta", AsyncMock())
    scheduled = []
    tasks = MagicMock()
    tasks.add_task = lambda func, *a, **k: scheduled.append((func, a, k))
    auth = MagicMock()
    auth.get_bot_identity = AsyncMock(return_value=None)
    await webhook.dispatch_github_event(event, payload, auth, "my-bot", tasks)
    for func, args, kwargs in scheduled:
        await func(*args, **kwargs)


def config_with(**values):
    config = MiraConfig()
    for name, value in values.items():
        section, _, field = name.partition("__")
        setattr(getattr(config, section), field, value)
    return config


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "config", "reason"),
    [
        (github_event(), config_with(filter__blocked_authors=["dev"]), SkipReason.BLOCKED),
        (github_event(), config_with(filter__allowed_authors=["x"]), SkipReason.NOT_ALLOWED),
        (github_event(body="@my-bot ignore"), None, SkipReason.IGNORE),
        (github_event(labels=[{"name": "mira-paused"}]), None, SkipReason.PAUSED),
        (
            github_event("synchronize"),
            config_with(review__review_on_synchronize=False),
            SkipReason.SYNC,
        ),
    ],
)
async def test_policy_skip_is_a_neutral_check_without_a_comment(
    db, monkeypatch, payload, config, reason
):
    provider = make_provider()

    await dispatch(monkeypatch, provider, payload, config)

    assert check(provider) == ("neutral", reason.value[1])
    assert provider.finish_check_run.await_args.kwargs["title"] == "Code Review Skipped"
    assert provider.start_check_run.await_args.args[0].head_sha == HEAD
    assert provider.comments == []


@pytest.mark.asyncio
async def test_base_branch_skip_is_a_neutral_check(db, monkeypatch):
    monkeypatch.setattr(webhook, "base_branch_is_filtered_for_repo", lambda *a, **k: True)
    provider = make_provider()

    await dispatch(monkeypatch, provider, github_event())

    assert check(provider) == ("neutral", SkipReason.BASE_BRANCH.value[1])


@pytest.mark.asyncio
async def test_bot_events_get_no_check(db, monkeypatch):
    provider = make_provider()

    await dispatch(monkeypatch, provider, github_event(sender="my-bot[bot]"))

    provider.start_check_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_skip_check_does_not_cover_a_real_result(db, monkeypatch):
    add(db, state="failed", head_sha=HEAD)
    provider = make_provider()

    await dispatch(monkeypatch, provider, github_event(labels=[{"name": "mira-paused"}]))

    provider.start_check_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_denied_command_is_a_neutral_check(db, provider):
    provider.get_repo_permission = AsyncMock(return_value="read")
    skipped = []

    await handlers.run_pr_command(
        provider, "acme", "app", 1, URL, "review", "eve", "my-bot", on_skip=skipped.append
    )

    assert skipped == [SkipReason.DENIED]
    assert check(provider) == ("neutral", SkipReason.DENIED.value[1])
    assert provider.comments == []


@pytest.mark.asyncio
async def test_permission_lookup_failure_is_not_reported_as_denied(db, provider):
    provider.get_repo_permission = AsyncMock(side_effect=ProviderError("cannot mint token"))
    skipped = []

    await handlers.run_pr_command(
        provider, "acme", "app", 1, URL, "review", "alice", "my-bot", on_skip=skipped.append
    )

    assert skipped == []
    [job] = rows(db)
    assert (job.state, job.reason_code) == ("failed", "permission_check_failed")
    assert "cannot mint token" in job.reason


@pytest.mark.asyncio
async def test_github_command_that_dies_before_the_review_is_recorded(db, monkeypatch):
    provider = make_provider()
    monkeypatch.setattr(webhook, "create_provider", lambda *_: provider)
    monkeypatch.setattr(webhook, "run_pr_command", AsyncMock(side_effect=ProviderError("502")))
    auth = MagicMock()
    auth.get_bot_identity = AsyncMock(return_value=None)
    payload = {
        **github_event("created"),
        "comment": {"body": "@my-bot review", "user": {"login": "alice", "id": 1}},
        "issue": {"number": 1},
    }

    await webhook.handle_comment(payload, auth, "my-bot")

    [job] = rows(db)
    assert (job.state, job.kind) == ("failed", "review")
    assert "command failed" in provider.comments[0]


# ── Repository lifecycle ──


def test_jobs_follow_their_repo(db):
    db.register_repo("acme", "other", 8)
    waiting = add(db, state="paused")
    done = add(db, state="completed")
    other = add(db, repo="other", state="paused")

    db.rename_repo("acme", "app", "renamed")
    moved = db.get_review_job(waiting.id)
    assert (moved.repo, moved.pr_url) == ("renamed", URL.replace("/app/", "/renamed/"))

    db.unregister_repo("acme", "renamed")
    assert db.get_review_job(waiting.id).reason_code == "repo_removed"
    assert db.get_review_job(done.id).state == "completed"
    assert db.get_review_job(other.id).state == "paused"

    db.delete_repo("acme", "renamed")
    assert db.get_review_job(done.id) is None
    db.delete_repos_by_installation(8)
    assert db.get_review_job(other.id) is None


# ── Merge conflicts on Forgejo ──


@pytest.mark.asyncio
async def test_forgejo_unmergeable_with_a_diff_claims_no_conflict(db):
    provider = make_provider(make_info(platform="forgejo", mergeable_state="dirty"))

    result = await make_engine(provider).review_pr(URL)

    assert result.comments
    assert "merge conflicts" not in "\n".join(provider.comments)


@pytest.mark.asyncio
async def test_forgejo_unmergeable_with_an_empty_diff_says_possible(db):
    provider = make_provider(make_info(platform="forgejo", mergeable_state="dirty"), diff="")

    result = await make_engine(provider).review_pr(URL)

    assert result.skip_code == "merge_conflict"
    assert "possible merge conflicts" in result.skipped_reason
    assert provider.get_pr_info.await_count == 1 + 3


@pytest.mark.asyncio
async def test_forgejo_still_checking_is_not_a_conflict(db):
    provider = make_provider(diff="")
    provider.get_pr_info.side_effect = [
        make_info(platform="forgejo", mergeable_state="dirty"),
        make_info(platform="forgejo", mergeable_state="clean"),
    ]

    result = await make_engine(provider).review_pr(URL)

    assert result.skip_code == "empty_diff"
