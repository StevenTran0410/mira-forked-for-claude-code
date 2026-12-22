"""Every way a review can end is visible on the PR and in the job row."""

from __future__ import annotations

import json
from contextlib import closing
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.exceptions import LLMError, ProviderError, UsageLimitError
from mira.index.store import IndexStore
from mira.models import UnresolvedThread
from mira.platforms import handlers
from mira.platforms.review_jobs import run_job
from mira.platforms.webhook_skips import SkipReason, skip_recorder
from tests.review_fakes import URL, check, make_db, make_engine, make_llm, make_provider

SECRET = "ghs_abcdefghij1234567890"


@pytest.fixture
def db(tmp_path, monkeypatch):
    return make_db(tmp_path, monkeypatch)


@pytest.fixture
def events(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr("mira.outbound_webhooks.dispatch_event", mock)
    return mock


async def run(provider, engine, **kwargs):
    return await run_job(
        provider,
        platform="github",
        owner="acme",
        repo="app",
        number=1,
        pr_url=URL,
        bot_name="my-bot",
        make_engine=lambda: engine,
        **kwargs,
    )


def only_job(db):
    jobs, total = db.list_review_jobs()
    assert total == 1
    return jobs[0]


@pytest.mark.asyncio
async def test_completed_job_records_usage_and_findings(db, events):
    provider = make_provider()
    result = await run(provider, make_engine(provider))

    assert result is not None
    job = only_job(db)
    assert (job.state, job.engine, job.author, job.head_sha) == (
        "completed",
        "builtin",
        "dev",
        "a" * 40,
    )
    assert (job.input_tokens, job.output_tokens, job.model_calls) == (10, 5, 1)
    assert (job.findings_drafted, job.findings_posted) == (1, 1)
    assert job.finished_at >= job.started_at > 0


@pytest.mark.asyncio
async def test_failure_before_placeholder_is_posted_without_internal_text(db, events):
    provider = make_provider()
    provider.get_pr_info.side_effect = ProviderError(f"Failed to fetch PR info: token {SECRET}")

    assert await run(provider, make_engine(provider)) is None

    job = only_job(db)
    assert (job.state, job.reason_code) == ("failed", "provider_error")
    assert SECRET not in job.reason and "Failed to fetch PR info" in job.reason
    [body] = provider.comments
    assert "Review failed: ProviderError" in body and "`@my-bot review`" in body
    assert "fetch PR info" not in body
    event, data = events.await_args.args
    assert event == "review.failed" and SECRET not in data["error"]


@pytest.mark.asyncio
async def test_diff_fetch_failure_fails_the_check(db, events):
    provider = make_provider()
    provider.get_pr_diff.side_effect = ProviderError("boom")

    await run(provider, make_engine(provider))

    assert check(provider)[0] == "failure"
    assert only_job(db).state == "failed"
    assert "Review failed" in provider.comments[0]


@pytest.mark.asyncio
async def test_job_row_explains_failure_when_nothing_can_reach_the_pr(db, events):
    provider = make_provider()
    error = ProviderError("cannot mint token")
    provider.get_pr_info.side_effect = error
    provider.find_bot_comment.side_effect = error

    await run(provider, make_engine(provider))

    assert "cannot mint token" in only_job(db).reason


@pytest.mark.asyncio
async def test_failure_after_placeholder_keeps_one_comment(db, events):
    provider = make_provider()
    llm = make_llm()
    engine = make_engine(provider, llm)
    engine._review_diff_internal = AsyncMock(
        side_effect=LLMError("completion_failed", model="m", error="x")
    )

    await run(provider, engine)

    [body] = provider.comments
    assert "LLM completion failed" in body and "`@my-bot review`" in body
    assert only_job(db).reason_code == "completion_failed"


@pytest.mark.asyncio
async def test_undelivered_findings_are_not_green(db, events):
    provider = make_provider()

    async def rejected(_info, result, **_kwargs):
        receipt = result.begin_delivery()
        receipt.begin(0)
        receipt.reject(0)

    provider.post_review.side_effect = rejected

    await run(provider, make_engine(provider))

    assert check(provider)[0] == "failure"
    job = only_job(db)
    assert (job.state, job.reason_code, job.findings_posted) == ("incomplete", "delivery_failed", 0)
    assert "could not be confirmed as posted" in provider.comments[-1]


@pytest.mark.asyncio
async def test_unpostable_walkthrough_without_findings_is_not_green(db, events):
    provider = make_provider()
    llm = make_llm()
    llm.review.return_value = '{"comments":[]}'
    provider.post_comment.side_effect = ProviderError("nope")
    provider.update_comment.side_effect = ProviderError("nope")

    await run(provider, make_engine(provider, llm, walkthrough=True))

    assert check(provider)[0] == "failure"
    assert only_job(db).reason_code == "walkthrough_not_posted"


@pytest.mark.asyncio
async def test_swallowed_usage_limit_pauses_before_anything_is_posted(db, events):
    provider = make_provider()
    llm = make_llm()
    limit = UsageLimitError(resets_at=2_000_000_000, message="limit")

    async def swallowed(*_args, **_kwargs):
        llm.usage_limit = limit
        raise limit

    llm.review.side_effect = swallowed
    thread = UnresolvedThread(thread_id="T1", path="app.py", line=1, body="**Old**")
    provider.get_unresolved_bot_threads = AsyncMock(return_value=[thread])
    provider.get_file_content = AsyncMock(return_value="first = 1\n")
    llm.complete = AsyncMock(return_value=json.dumps({"results": [{"id": "T1", "fixed": True}]}))
    engine = make_engine(provider, llm, walkthrough=True, auto_resolve_conversations=True)

    assert await run(provider, engine) is None

    job = only_job(db)
    assert (job.state, job.reason_code, job.attempts) == ("paused", "usage_limit", 0)
    assert job.resume_at == 2_000_000_000
    expected = (
        "Review paused: usage limit reached, continues automatically after 2033-05-18 03:33 UTC"
    )
    assert check(provider) == ("neutral", expected)
    [body] = provider.comments
    assert expected in body
    provider.post_review.assert_not_awaited()
    provider.resolve_threads.assert_not_awaited()
    events.assert_not_awaited()
    assert db.get_last_reviewed_sha("acme", "app", 1) == ""
    with closing(IndexStore.open("acme", "app")) as store:
        assert store.list_review_events_for_pr(1) == []


@pytest.mark.asyncio
async def test_verified_threads_are_resolved_on_a_normal_run(db, events):
    provider = make_provider()
    llm = make_llm()
    thread = UnresolvedThread(thread_id="T1", path="app.py", line=1, body="**Old**")
    provider.get_unresolved_bot_threads = AsyncMock(return_value=[thread])
    provider.get_file_content = AsyncMock(return_value="first = 1\n")
    llm.complete = AsyncMock(return_value=json.dumps({"results": [{"id": "T1", "fixed": True}]}))

    await run(provider, make_engine(provider, llm, auto_resolve_conversations=True))

    provider.resolve_threads.assert_awaited_once()


@pytest.mark.asyncio
async def test_busy_review_is_skipped_without_a_row(db, events):
    from mira.core.review_status import tracker

    tracker.start("acme/app", 1, "", URL)
    skipped = []
    try:
        assert await run(make_provider(), None, on_skip=skipped.append) is None
    finally:
        tracker.complete("acme/app", 1)
    assert skipped == [SkipReason.BUSY]
    assert db.list_review_jobs()[1] == 0


@pytest.mark.asyncio
async def test_failed_question_is_answered_on_the_pr(db, monkeypatch):
    provider = make_provider()
    provider.get_repo_permission = AsyncMock(return_value="write")
    llm = MagicMock()
    llm.complete = AsyncMock(side_effect=RuntimeError(f"internal {SECRET}"))
    monkeypatch.setattr(handlers, "create_llm", lambda _config: llm)

    await handlers.run_pr_command(
        provider, "acme", "app", 1, URL, "why?", "alice", "my-bot", user_id=1
    )

    [body] = provider.comments
    assert "couldn't answer" in body and "RuntimeError" in body and SECRET not in body


@pytest.mark.asyncio
async def test_model_setup_failure_on_command_is_visible(db, events, monkeypatch):
    provider = make_provider()
    provider.get_repo_permission = AsyncMock(return_value="write")

    def broken(_config):
        raise LLMError("no_api_key", api_key_env="X")

    monkeypatch.setattr(handlers, "create_llm", broken)

    await handlers.run_pr_command(provider, "acme", "app", 1, URL, "review", "alice", "my-bot")

    assert only_job(db).reason_code == "no_api_key"
    assert "No API key found" in provider.comments[0]


@pytest.mark.asyncio
async def test_note_failure_before_dispatch_is_recorded(db, monkeypatch):
    from mira.platforms.gitlab import webhook

    provider = make_provider()
    provider.get_pr_info.side_effect = ProviderError("502")
    monkeypatch.setattr(webhook, "create_provider", lambda *_: provider)
    auth = MagicMock()
    auth.get_token = AsyncMock(return_value="t")
    auth.get_bot_identity = AsyncMock(return_value=None)
    payload = {
        "object_attributes": {"note": "@my-bot review"},
        "project": {
            "path_with_namespace": "acme/app",
            "web_url": "https://gitlab.invalid/acme/app",
        },
        "merge_request": {"iid": 1},
        "user": {"username": "alice"},
    }

    await webhook.handle_gitlab_note(payload, auth, "my-bot")

    job = only_job(db)
    assert (job.platform, job.state, job.kind) == ("gitlab", "failed", "review")
    assert "command failed" in provider.comments[0]


@pytest.mark.asyncio
async def test_policy_skips_get_a_row(db):
    scheduled = []
    tasks = MagicMock()
    tasks.add_task = lambda func, *args: scheduled.append(func(*args))
    payload = {"repository": {"full_name": "acme/app"}, "pull_request": {"number": 1}}
    record = skip_recorder(tasks, "github", "pull_request", payload, "")

    record(SkipReason.PAUSED)
    record(SkipReason.BOT)
    for task in scheduled:
        await task

    job = only_job(db)
    assert (job.state, job.reason_code, job.pr_number) == ("skipped", "paused", 1)
