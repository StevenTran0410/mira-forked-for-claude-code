"""Paused, queued and interrupted jobs run again on their own row."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.dashboard.db import AppDatabase
from mira.exceptions import UsageLimitError
from mira.platforms import handlers, review_jobs
from mira.platforms.review_jobs import (
    enqueue_index_retry,
    recover_interrupted,
    register_index_runner,
    register_provider_factory,
    resume_loop,
    resume_once,
    run_job,
)
from tests.review_fakes import URL, make_db, make_engine, make_info, make_provider


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(review_jobs, "_provider_factories", {})
    monkeypatch.setattr(review_jobs, "_index_runner", None)
    monkeypatch.setattr("mira.outbound_webhooks.dispatch_event", AsyncMock())
    return make_db(tmp_path, monkeypatch)


@pytest.fixture
def provider(db, monkeypatch):
    fake = make_provider()
    register_provider_factory("github", lambda owner, repo: fake)
    monkeypatch.setattr(handlers, "build_engine", lambda p, bot, **_: make_engine(p, bot_name=bot))
    return fake


def paused(db, **values):
    return db.create_review_job(
        **{
            "owner": "acme",
            "repo": "app",
            "pr_number": 1,
            "pr_url": URL,
            "state": "paused",
            "resume_at": time.time() - 1,
            **values,
        }
    )


@pytest.mark.asyncio
async def test_due_job_completes_on_the_same_row_after_a_restart(db, provider, tmp_path):
    job = paused(db, input_tokens=100)
    later = paused(db, pr_number=2, resume_at=time.time() + 3600)
    restarted = AppDatabase(url=str(tmp_path / "app.db"), admin_password="x")

    assert await resume_once("my-bot") == 1

    row = restarted.get_review_job(job.id)
    assert (row.state, row.attempts, row.input_tokens) == ("completed", 1, 110)
    assert restarted.get_review_job(later.id).state == "paused"
    assert restarted.list_review_jobs()[1] == 2
    provider.post_review.assert_awaited_once()


@pytest.mark.asyncio
async def test_closed_pr_is_skipped(db, provider):
    provider.get_pr_info.return_value = make_info(state="closed")
    job = paused(db)

    await resume_once("my-bot")

    row = db.get_review_job(job.id)
    assert (row.state, row.reason_code) == ("skipped", "pr_closed")
    provider.post_review.assert_not_awaited()
    assert "closed" in provider.comments[0]


@pytest.mark.asyncio
async def test_interrupted_job_is_run_again(db, provider):
    job = paused(db, state="running", attempts=1)

    recover_interrupted()
    await resume_once("my-bot")

    row = db.get_review_job(job.id)
    assert (row.state, row.attempts) == ("completed", 2)


@pytest.mark.asyncio
async def test_review_rest_without_remaining_files_is_skipped(db, provider):
    job = paused(db, kind="review_rest")

    await resume_once("my-bot")

    assert db.get_review_job(job.id).reason_code == "no_remaining"


@pytest.mark.asyncio
async def test_missing_provider_fails_visibly(db):
    job = paused(db, platform="gitlab")

    await resume_once("my-bot")

    assert db.get_review_job(job.id).reason_code == "no_provider"


@pytest.mark.asyncio
async def test_new_review_replaces_a_paused_one(db, provider):
    old = paused(db)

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

    assert db.get_review_job(old.id).reason_code == "superseded"
    assert await resume_once("my-bot") == 0


@pytest.mark.asyncio
async def test_index_retry_runs_the_registered_callback(db):
    first = enqueue_index_retry("github", "acme", "app", 1.0, "limit")
    assert enqueue_index_retry("github", "acme", "app", 2.0, "limit") == first
    limit = UsageLimitError(resets_at=time.time() + 600, message="again")
    runner = AsyncMock(side_effect=[limit, None])
    register_index_runner(runner)

    await resume_once("my-bot")
    row = db.get_review_job(first)
    assert (row.state, row.attempts, row.resume_at) == ("paused", 0, limit.resets_at)

    db.update_review_job(first, resume_at=1.0)
    await resume_once("my-bot")
    assert db.get_review_job(first).state == "completed"
    assert runner.await_args.args[0].repo == "app"


@pytest.mark.asyncio
async def test_loop_picks_up_due_jobs_until_cancelled(db, provider):
    job = paused(db)

    task = asyncio.create_task(resume_loop("my-bot", interval=0.01))
    for _ in range(500):
        await asyncio.sleep(0.01)
        if db.get_review_job(job.id).state == "completed":
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert db.get_review_job(job.id).state == "completed"


@pytest.mark.asyncio
async def test_create_app_registers_factories(db):
    from mira.platforms.server import create_app

    app_auth = MagicMock()
    gitlab_auth = MagicMock()
    gitlab_auth.get_token = AsyncMock(return_value="t")
    create_app(app_auth, "secret", "my-bot", gitlab_auth=gitlab_auth, gitlab_webhook_secret="s")

    factories = review_jobs._provider_factories
    assert set(factories) == {"github", "gitlab"}
    assert type(factories["github"]("acme", "app")).__name__ == "GitHubProvider"
    assert type(await factories["gitlab"]("acme", "app")).__name__ == "GitLabProvider"
