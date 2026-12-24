"""A usage limit during indexing queues a retry that resumes by itself."""

import asyncio
import json
import re
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from mira.config import LLMConfig
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.dashboard.routers.admin import _register_and_index_repo
from mira.dashboard.routers.repos import trigger_index
from mira.exceptions import UsageLimitError
from mira.index.status import IndexingTracker
from mira.index.store import IndexStore
from mira.platforms import index_handlers, review_jobs
from mira.platforms.server import create_app

_FILES = {f"f{n}.py": "# padding\n" * 600 for n in range(3)}
_REPOS = ["one", "two", "three"]


class Fetcher:
    async def default_branch(self, owner, repo):
        return "main"

    async def repo_tree(self, owner, repo, ref):
        return list(_FILES)

    async def repo_tarball(self, owner, repo, ref, **kwargs):
        return dict(_FILES)

    async def file_content(self, owner, repo, path, ref, **kwargs):
        return _FILES.get(path)


class Models:
    """Every provider instance shares one allowance of ``left`` calls."""

    def __init__(self):
        self.left = 1
        self.files: list[str] = []

    def __call__(self, config):
        model = SimpleNamespace(config=LLMConfig(model="synthetic"), usage_limit=None)

        async def complete(messages, **kwargs):
            if self.left == 0:
                raise UsageLimitError(resets_at=time.time() + 3600, message="limit")
            self.left -= 1
            names = re.findall(r"^### (f\d\.py)$", messages[0]["content"], re.M)
            self.files += names
            return json.dumps(
                {
                    "files": [{"path": p, "summary": "done"} for p in names],
                    "directories": [{"path": "(root)", "summary": "Root."}],
                }
            )

        model.complete = complete
        return model


@pytest.fixture(params=["sqlite", "postgres"])
def env(request, tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    if request.param == "postgres":
        url = request.getfixturevalue("postgres_url")
        monkeypatch.setenv("DATABASE_URL", url)
    else:
        url = str(tmp_path / "app.db")
        monkeypatch.delenv("DATABASE_URL", raising=False)
    models = Models()
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic")
    monkeypatch.setenv("MIRA_GITLAB_TOKEN", "synthetic")
    monkeypatch.setattr("mira.platforms.fetch.make_fetcher", lambda *args: Fetcher())
    monkeypatch.setattr("mira.llm.create_llm", models)
    monkeypatch.setattr("mira.index.indexer.create_llm", models)
    monkeypatch.setattr("mira.platforms.index_handlers.create_llm", models)
    monkeypatch.setattr("mira.index.indexer._queue_vulnerability_scan", lambda *args: None)
    monkeypatch.setattr("mira.outbound_webhooks.dispatch_event", AsyncMock())
    monkeypatch.setattr("mira.index.status.tracker", IndexingTracker())
    monkeypatch.setattr(review_jobs, "_index_runner", None)
    with closing(AppDatabase(url, admin_password="synthetic")) as db:
        monkeypatch.setattr(api, "_app_db", db)
        create_app()
        yield SimpleNamespace(db=db, models=models, url=url)


async def _background(call):
    before = asyncio.all_tasks()
    await call
    await asyncio.gather(*(asyncio.all_tasks() - before))


async def _start(env, entry):
    env.db.register_repo("grp", "one", platform="gitlab")
    if entry == "register":
        await _background(
            _register_and_index_repo(
                "gitlab", "MIRA_GITLAB_TOKEN", SimpleNamespace(project="grp/one")
            )
        )
    elif entry == "manual":
        request = Request({"type": "http", "state": {"user": SimpleNamespace(is_admin=True)}})
        await _background(trigger_index("grp", "one", request))
    elif entry == "push":
        await index_handlers.run_incremental_index(
            "grp", "one", Fetcher(), list(_FILES), [], "main", platform="gitlab"
        )
    else:
        env.db.set_repo_index_mode("grp", "one", "full", platform="gitlab")
        env.db.set_repo_status("grp", "one", "indexing", platform="gitlab")
        await api._run_initial_indexing("full")


def _jobs(env):
    return env.db.list_review_jobs()[0]


def _status(env, repo="one"):
    return env.db.get_repo("grp", repo, platform="gitlab").status


def _make_due(env):
    for job in _jobs(env):
        if job.state == "paused":
            env.db.update_review_job(job.id, resume_at=1.0)


@pytest.mark.parametrize("entry", ["register", "manual", "push", "initial"])
async def test_usage_limit_queues_a_retry_that_finishes_the_index(env, entry, monkeypatch):
    await _start(env, entry)

    assert _status(env) == "incomplete"
    [job] = _jobs(env)
    assert (job.kind, job.state, job.platform, job.pr_number) == ("index", "paused", "gitlab", 0)
    assert job.resume_at > time.time() + 3000
    assert await review_jobs.resume_once("bot") == 0

    # Still limited: the same row waits again.
    _make_due(env)
    assert await review_jobs.resume_once("bot") == 1
    [again] = _jobs(env)
    assert (again.id, again.state, again.attempts) == (job.id, "paused", 0)
    assert again.resume_at > time.time() + 3000

    # A restart in between loses nothing.
    with closing(AppDatabase(env.url, admin_password="synthetic")) as restarted:
        monkeypatch.setattr(api, "_app_db", restarted)
        env.db = restarted
        create_app()
        review_jobs.recover_interrupted()
        env.models.left = 100
        _make_due(env)
        assert await review_jobs.resume_once("bot") == 1

        assert _status(env) == "ready"
        assert [(j.id, j.state) for j in _jobs(env)] == [(job.id, "completed")]
    # Only the files that were missing were summarised again.
    assert sorted(env.models.files) == sorted(_FILES)


async def test_initial_indexing_stops_at_the_limit_and_queues_the_rest(env):
    for repo in _REPOS:
        env.db.register_repo("grp", repo, platform="gitlab")
        env.db.set_repo_index_mode("grp", repo, "full", platform="gitlab")
        env.db.set_repo_status("grp", repo, "indexing", platform="gitlab")
    env.models.left = 0

    await api._run_initial_indexing("full")

    assert [_status(env, r) for r in _REPOS] == ["incomplete"] * 3
    assert sorted((j.repo, j.state) for j in _jobs(env)) == sorted((r, "paused") for r in _REPOS)
    for repo in _REPOS:
        # A push before the retry must reconcile, not publish the pushed files as ready.
        with (
            closing(IndexStore.open("grp", repo, platform="gitlab")) as store,
            store.index_restart_status(assume_pending=False) as pending,
        ):
            assert pending

    env.models.left = 100
    _make_due(env)
    assert await review_jobs.resume_once("bot") == 3
    assert [_status(env, r) for r in _REPOS] == ["ready"] * 3
    assert {j.state for j in _jobs(env)} == {"completed"}


async def test_retry_of_an_already_finished_repo_calls_no_model(env):
    await _start(env, "register")
    env.models.left = 100
    await _start(env, "manual")
    assert _status(env) == "ready"

    calls = env.models.left
    _make_due(env)
    assert await review_jobs.resume_once("bot") == 1
    assert env.models.left == calls
    assert _jobs(env)[0].state == "completed"


async def test_a_second_limit_during_a_retry_keeps_one_waiting_row(env):
    await _start(env, "register")
    _make_due(env)
    [running] = env.db.claim_due_paused(time.time())
    newer = review_jobs.enqueue_index_retry("gitlab", "grp", "one", time.time() + 60, "limit")
    assert newer != running.id

    await review_jobs.run_claimed_job(running, "bot")

    assert sorted((j.id, j.state) for j in _jobs(env)) == [
        (running.id, "skipped"),
        (newer, "paused"),
    ]


async def test_resume_takes_the_app_installation_token(env, monkeypatch):
    env.db.register_repo("grp", "one", 7)
    env.db.set_repo_status("grp", "one", "incomplete")
    seen = []
    # The synthetic app cannot download a code map; only the token matters here.
    monkeypatch.setattr("mira.index.indexer.open_index", AsyncMock(return_value=None))
    monkeypatch.delenv("GITHUB_TOKEN")
    monkeypatch.setattr(
        "mira.platforms.fetch.make_fetcher", lambda *args: seen.append(args) or Fetcher()
    )
    create_app(SimpleNamespace(get_installation_token=AsyncMock(return_value="app-7")), "secret")
    review_jobs.enqueue_index_retry("github", "grp", "one", 1.0, "limit")
    env.models.left = 100

    assert await review_jobs.resume_once("bot") == 1

    assert seen == [("github", "app-7")]
    assert env.db.get_repo("grp", "one").status == "ready"
