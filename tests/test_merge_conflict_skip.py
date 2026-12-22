"""Merge-conflict PRs must not look like clean empty reviews."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.core import engine as engine_module
from mira.models import ThreadDecision
from mira.platforms.review_jobs import run_job
from mira.providers.github import GitHubProvider
from tests.review_fakes import URL, check, make_db, make_engine, make_info, make_provider


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(engine_module, "_MERGEABLE_RETRY_DELAY", 0)


@pytest.fixture
def db(tmp_path, monkeypatch):
    return make_db(tmp_path, monkeypatch)


@pytest.mark.asyncio
async def test_conflict_with_empty_diff_is_skipped_visibly(db):
    provider = make_provider(make_info(mergeable_state="dirty"), diff="")

    for _ in range(2):
        await run_job(
            provider,
            platform="github",
            owner="acme",
            repo="app",
            number=1,
            pr_url=URL,
            bot_name="my-bot",
            make_engine=lambda: make_engine(provider),
        )

    [body] = provider.comments
    assert "merge conflicts" in body and "`@my-bot review`" in body
    conclusion, summary = check(provider)
    assert conclusion == "neutral" and "merge conflicts" in summary
    jobs, total = db.list_review_jobs()
    assert total == 2
    assert {(j.state, j.reason_code) for j in jobs} == {("skipped", "merge_conflict")}
    provider.post_review.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_mergeability_is_asked_again(db):
    provider = make_provider(diff="")
    provider.get_pr_info.side_effect = [
        make_info(mergeable_state=""),
        make_info(mergeable_state="unknown"),
        make_info(mergeable_state="dirty"),
    ]

    result = await make_engine(provider).review_pr(URL)

    assert result.skip_code == "merge_conflict"


@pytest.mark.asyncio
async def test_empty_diff_without_conflict_says_so(db):
    provider = make_provider(diff="")

    result = await make_engine(provider).review_pr(URL)

    assert provider.get_pr_info.await_count == 1 + 3
    assert result.skip_code == "empty_diff"
    assert "diff is empty" in provider.comments[0]
    assert check(provider)[0] == "neutral"


@pytest.mark.asyncio
@pytest.mark.parametrize("walkthrough", [True, False])
async def test_conflict_with_a_diff_is_reviewed_with_a_note(db, walkthrough):
    provider = make_provider(make_info(mergeable_state="dirty"))

    result = await make_engine(provider, walkthrough=walkthrough).review_pr(URL)

    assert result.skipped_reason is None and result.comments
    provider.post_review.assert_awaited_once()
    assert "has merge conflicts" in provider.comments[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mergeable", "reported", "expected"),
    [(False, "unknown", "dirty"), (None, "unknown", "unknown"), (True, "clean", "clean")],
)
async def test_github_maps_mergeability(monkeypatch, mergeable, reported, expected):
    provider = GitHubProvider("synthetic-token")
    client = MagicMock()
    pr = client.get_repo.return_value.get_pull.return_value
    pr.title, pr.body, pr.html_url, pr.number, pr.user = "t", "", URL, 1, None
    pr.base.ref, pr.head.ref, pr.head.sha = "main", "change", "abc"
    pr.mergeable, pr.mergeable_state, pr.state = mergeable, reported, "open"
    monkeypatch.setattr(provider, "_make_client", AsyncMock(), raising=False)
    monkeypatch.setattr(provider, "_make_client", lambda _token: client)

    info = await provider.get_pr_info(URL)

    assert (info.mergeable_state, info.state) == (expected, "open")


@pytest.mark.asyncio
async def test_verified_threads_are_resolved_when_a_conflict_skips(db, monkeypatch):
    decision = ThreadDecision("T1", "app.py", 1, "issue", fixed=True)
    verified = AsyncMock(return_value=(1, 0, [], [decision]))
    monkeypatch.setattr(engine_module, "resolve_verified_threads", verified)
    provider = make_provider(make_info(mergeable_state="dirty"), diff="")
    provider.get_all_bot_threads.return_value = [MagicMock()]

    result = await make_engine(provider, auto_resolve_conversations=True).review_pr(URL)

    assert result.skip_code == "merge_conflict"
    provider.resolve_threads.assert_awaited_once()
