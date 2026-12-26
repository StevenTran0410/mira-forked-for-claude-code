"""Local-only mode and the repository allowlist, through the poller.

A fake GitHub over real HTTP records every write; a fake ``claude`` reads the checkout.
"""

from __future__ import annotations

import json
import os
from functools import partial
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira import config as config_module
from mira.claude_code import pause
from mira.claude_code.settings import SETTINGS_KEY, ClaudeSettings, load_settings, save_settings
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.deployment import PublishingDisabled, check_request, local_only, repo_allowed
from mira.exceptions import UsageLimitError
from mira.index.store import IndexStore
from mira.ledger import Ledger
from mira.models import PRInfo
from mira.platforms import profiles, review_jobs
from mira.platforms.github import auth as auth_module
from mira.platforms.github import poller as poller_module
from mira.platforms.github import webhook
from mira.platforms.github.auth import GitHubAppAuth
from mira.platforms.github.poller import Poller
from mira.platforms.index_handlers import queue_index_retry
from mira.pr_status import state_of
from mira.providers import create_provider
from mira.providers import github as provider_module
from tests.fakes import sim_claude
from tests.fakes.sim_github import SimGitHub

OWNER = "octo-owner"
BOT = "mira-bot"
APP = "acme/app"
OTHER = "acme/unlisted"
BAD = "def mean(values):\n    return sum(values) / len(values)\n"


class World:
    def __init__(self, tmp_path, monkeypatch) -> None:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = serialization.Encoding.PEM
        private = key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        public = key.public_key().public_bytes(pem, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.github = SimGitHub(public.decode())
        self.github.add_tree(APP, {"app/db.py": "x = 1\n"})
        self.github.add_tree(OTHER, {"app/db.py": "x = 1\n"})
        url = self.github.serve(18040)
        # The registry keeps the API address it first saw.
        profiles._load.cache_clear()

        monkeypatch.setenv("MIRA_GITHUB_API_URL", url)
        for module in (auth_module, poller_module, provider_module):
            monkeypatch.setattr(module, "_GITHUB_API_URL", url)
        monkeypatch.setattr(provider_module, "_GRAPHQL_URL", f"{url}/graphql")
        monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "index"))
        monkeypatch.delenv("DATABASE_URL", raising=False)

        self.claude = tmp_path / "claude"
        sim_claude.install(self.claude)
        monkeypatch.setenv("PATH", f"{self.claude}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setattr(
            config_module,
            "_global_defaults",
            {
                "llm": {"provider": "claude-cli", "model": "sonnet", "review_model": "sonnet"},
                "review": {"engine": "claude_code", "walkthrough": True},
                "claude": {
                    "account": OWNER,
                    "checkout_dir": str(tmp_path / "checkouts"),
                    "config_dir": str(tmp_path / "cli"),
                    "timeout_seconds": 60,
                },
            },
        )
        self.db = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
        monkeypatch.setattr(api, "_app_db", self.db)
        monkeypatch.setattr(pause, "_memory", None)
        self.counted: list[str] = []

        async def count(app_auth, installation_id, repos):
            self.counted += [r["full_name"] for r in repos]

        monkeypatch.setattr(webhook, "_count_files_for_repos", count)
        monkeypatch.setattr(webhook, "_schedule_contributor_backfill", MagicMock())

        self.auth = GitHubAppAuth("1", private)
        record = self.db

        def provider_for(owner, repo):
            installation = record.get_repo(owner, repo).installation_id
            return create_provider(
                "github", partial(self.auth.get_installation_token, installation)
            )

        monkeypatch.setitem(review_jobs._provider_factories, "github", provider_for)
        self.poller = Poller(self.auth, BOT, sleep=AsyncMock())

    async def round(self) -> None:
        await self.poller.poll_round()
        await self.poller.tasks.drain()
        assert self.poller._errors == []

    def jobs(self, number: int, repo: str = APP) -> list:
        owner, name = repo.split("/")
        return self.db.list_review_jobs(owner=owner, repo=name, pr_number=number)[0]

    def open_pr(self, name: str, repo: str = APP, author: str = OWNER) -> int:
        return self.github.open_change(repo, author, {f"app/{name}.py": BAD}, title=f"Add {name}")

    def calls(self) -> list:
        return sim_claude.calls(self.claude)


@pytest.fixture
async def world(tmp_path, monkeypatch):
    built = World(tmp_path, monkeypatch)
    yield built
    await built.poller.close()
    built.github.close()
    profiles._load.cache_clear()


async def test_nothing_is_written_to_github(world, monkeypatch):
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")
    github = world.github
    await world.round()

    number = world.open_pr("first")
    await world.round()
    job = world.jobs(number)[0]
    assert (job.state, job.reason) == ("completed", "")
    assert github.writes == []

    report = world.db.get_review_report(job.id)
    finding = report["findings"][0]
    assert (finding["path"], finding["line"], finding["severity"]) == ("app/first.py", 2, "warning")
    assert finding["title"] and finding["body"] and finding["verification"] == "confirmed"
    assert report["published"] is False and report["turns"] > 0 and report["models"]
    assert job.head_sha == github.head_of(APP, number)
    assert job.input_tokens and job.output_tokens and job.findings_posted == 0
    used = [c["usage"] for c in world.calls()]
    assert job.input_tokens == sum(
        u["input_tokens"] + u["cache_read_input_tokens"] + u["cache_creation_input_tokens"]
        for u in used
    )
    assert job.output_tokens == sum(u["output_tokens"] for u in used)

    big = world.github.open_change(
        APP, OWNER, {"app/big.py": BAD, "app/huge.py": "x = 1\n" * 40_000}, title="Add big"
    )
    await world.round()
    skipped = world.db.get_review_report(world.jobs(big)[0].id)["skipped_files"]
    assert [f["path"] for f in skipped] == ["app/huge.py"] and skipped[0]["reason"]
    assert github.writes == []

    head = github.commit_change(APP, number, {"app/first.py": BAD + "\nA = 1\n"})
    await world.round()
    assert (world.jobs(number)[0].state, world.jobs(number)[0].head_sha) == ("completed", head)

    before = len(world.calls())
    for text in ("help", "why is this a problem?", "pause", "resume"):
        github.comment(APP, number, f"@{BOT} {text}", user=OWNER)
    await world.round()
    assert len(world.calls()) == before, "an answer nobody can read costs no model call"

    jobs = len(world.jobs(number))
    github.comment(APP, number, f"@{BOT} review", user=OWNER)
    await world.round()
    assert len(world.jobs(number)) == jobs + 1 and world.jobs(number)[0].state == "completed"

    other = world.open_pr("foreign", author="mallory")
    await world.round()
    assert world.jobs(other)[0].reason_code == "subscription_author"

    sim_claude.control(world.claude, mode="not_logged_in")
    broken = world.open_pr("broken")
    await world.round()
    assert world.jobs(broken)[0].reason_code == "claude_not_logged_in"

    sim_claude.control(world.claude, limit_on="verify", round=1, reset="11:59pm")
    limited = world.open_pr("limited")
    await world.round()
    assert world.jobs(limited)[0].state == "paused"

    sim_claude.control(world.claude)
    pause.clear_pause()
    world.db.wake_usage_limited_jobs(0)
    assert await review_jobs.resume_once(BOT) == 1
    assert world.jobs(limited)[0].state == "completed"

    assert github.writes == []
    assert github.rejected == []


async def test_without_local_only_the_same_run_posts(world):
    await world.round()
    number = world.open_pr("first")
    await world.round()

    assert world.jobs(number)[0].state == "completed"
    assert any(w["path"].endswith("/reviews") for w in world.github.writes)
    assert world.db.get_review_report(world.jobs(number)[0].id)["published"] is True


async def test_repositories_outside_the_allowlist_cost_nothing(world, monkeypatch):
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")
    monkeypatch.setenv("MIRA_REPOS", f" {APP.upper()} ")
    await world.round()
    world.open_pr("hidden", repo=OTHER)
    world.github.push(OTHER, [("added", "more.py")])
    await world.round()

    assert world.calls() == []
    assert world.db.get_repo("acme", "unlisted") is None
    assert world.counted == [APP]
    assert world.db.list_review_jobs()[1] == 0
    assert world.db.list_poll_repos() == [APP]
    assert [r["full_name"] for r in await world.auth.list_installation_repos(1)] == [APP]
    assert not repo_allowed(OTHER)


async def test_webhook_events_of_other_repositories_are_dropped(world, monkeypatch):
    monkeypatch.setenv("MIRA_REPOS", APP)
    tasks = MagicMock()
    payload = {
        "action": "opened",
        "repository": {"full_name": OTHER, "name": "unlisted", "owner": {"login": "acme"}},
        "pull_request": {"number": 1, "head": {"sha": "a"}},
    }
    status = await webhook.dispatch_github_event("pull_request", payload, world.auth, BOT, tasks)

    assert status == "ignored"
    tasks.add_task.assert_not_called()


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/repos/a/b/issues/1/comments", "{}"),
        ("PATCH", "/repos/a/b/check-runs/1", "{}"),
        ("DELETE", "/repos/a/b/issues/1/labels/x", None),
        ("PUT", "/repos/a/b/pulls/1/merge", None),
        ("POST", "/graphql", json.dumps({"query": "mutation { x }"})),
        ("POST", "/graphql", json.dumps({"query": "query { x } mutation { y }"})),
        ("POST", "/graphql", "not json"),
    ],
)
def test_the_request_guard_refuses_writes(monkeypatch, method, path, body):
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")
    url = f"https://api.github.com{path}"

    with pytest.raises(PublishingDisabled):
        check_request(method, url, body)
    # The library calls themselves are guarded, so nothing leaves this process.
    with pytest.raises(PublishingDisabled), httpx.Client() as client:
        client.request(method, url, content=body)
    with pytest.raises(PublishingDisabled):
        requests.request(method, url, data=body, timeout=1)


@pytest.mark.parametrize(
    "method,url,body",
    [
        ("GET", "https://api.github.com/repos/a/b", None),
        ("POST", "https://api.github.com/app/installations/1/access_tokens", None),
        ("POST", "https://api.github.com/graphql", json.dumps({"query": "\nquery($a: Int) {b}"})),
        ("POST", "https://hooks.example.com/notify", "{}"),
    ],
)
def test_the_request_guard_lets_reads_and_sign_in_pass(monkeypatch, method, url, body):
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")

    check_request(method, url, body)


async def test_provider_writes_are_quiet(monkeypatch):
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")
    provider = create_provider("github", "token")
    pr = PRInfo("", "", "", "", "https://github.com/a/b/pull/1", 1, "a", "b", head_sha="s")

    await provider.post_comment(pr, "x")
    await provider.add_label(pr, "x")
    assert await provider.start_check_run(pr) is None
    assert await provider.resolve_threads(pr, ["t"]) == 0


def test_the_deployment_setting_wins_over_the_dashboard(tmp_path, monkeypatch):
    database = AppDatabase(str(tmp_path / "app.db"), admin_password="test-password")
    monkeypatch.setattr(api, "_app_db", database)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    monkeypatch.delenv("MIRA_LOCAL_ONLY", raising=False)
    assert local_only() is False

    save_settings(ClaudeSettings(local_only=True))
    assert local_only() is True
    save_settings(ClaudeSettings(local_only=False))
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")
    assert local_only() is True
    assert client.get("/api/claude/settings").json()["effective"]["local_only"] is True


def test_an_unreadable_setting_publishes_nothing(monkeypatch):
    broken = MagicMock()
    broken.get_setting.side_effect = RuntimeError("database is down")
    monkeypatch.setattr(api, "_app_db", broken)
    monkeypatch.delenv("MIRA_LOCAL_ONLY", raising=False)

    assert local_only() is True


async def test_verdicts_and_totals(world, monkeypatch):
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")
    await world.round()
    number = world.open_pr("first")
    await world.round()
    world.github.commit_change(APP, number, {"app/first.py": BAD + "\nA = 1\n"})
    await world.round()
    job = world.jobs(number)[0]

    app = FastAPI()
    app.include_router(api.router)

    @app.middleware("http")
    async def as_admin(request, call_next):
        request.state.user = MagicMock(is_admin=True)
        return await call_next(request)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://dashboard"
    ) as client:
        finding = (await client.get(f"/api/review-jobs/{job.id}")).json()["report"]["findings"][0]
        assert finding["verdict"] is None
        path = f"/api/review-jobs/{job.id}/findings/{finding['id']}/verdict"
        assert (await client.put(path, json={"verdict": "perhaps"})).status_code == 422
        saved = await client.put(path, json={"verdict": "valid", "note": "real"})
        assert saved.status_code == 200

        older = world.jobs(number)[1]
        shown = (await client.get(f"/api/review-jobs/{older.id}")).json()["report"]["findings"][0]
        assert (shown["verdict"], shown["note"]) == ("valid", "real")

        totals = (await client.get("/api/evaluation")).json()
        assert totals["total"]["reviews"] == 2 and totals["total"]["failures"] == 0
        assert totals["total"]["findings"] == 1, "the same finding of a second push counts once"
        assert totals["total"]["share_valid"] == 1.0
        assert totals["total"]["tokens"] > 0 and totals["total"]["median_seconds"] > 0
        assert [r["name"] for r in totals["repos"]] == [APP] and len(totals["weeks"]) == 1

        await client.put(path, json={"verdict": None})
        assert (await client.get("/api/evaluation")).json()["total"]["judged"] == 0
    assert world.github.writes == []


@pytest.mark.parametrize("status", ["pending", "ready", "incomplete"])
@pytest.mark.parametrize("auto", ["", "0"])
async def test_a_push_to_the_default_branch_and_auto_index(world, monkeypatch, status, auto):
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")
    monkeypatch.setenv("MIRA_AUTO_INDEX", auto)
    await world.round()
    if status != "pending":
        # A run that claimed the index and never finished needs reconciling.
        store = IndexStore.open("acme", "app")
        if status == "incomplete":
            store.claim_index_run()
        store.close()
        world.db.set_repo_status("acme", "app", status)

    body = "".join(f"def f{i}(value):\n    return value + {i}\n\n\n" for i in range(40))
    world.github.repos[APP]["files"]["app/db.py"] = body
    world.github.push(APP, [("added", "app/more.py")])
    world.github.repos[APP]["files"]["app/more.py"] = body
    await world.round()

    indexes = status != "pending" and auto == ""
    print("CALLS", status, repr(auto), len(world.calls()), world.db.get_repo("acme", "app").status)
    assert bool(world.calls()) is indexes
    assert world.github.writes == []


async def test_a_queued_index_retry_and_merge_index_nothing(world, monkeypatch):
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")
    await world.round()
    limit = UsageLimitError(resets_at=1, message="limit")
    queue_index_retry("github", "acme", "app", limit)
    assert world.db.list_review_jobs()[1] == 1, "queued while automatic indexing is on"

    monkeypatch.setenv("MIRA_AUTO_INDEX", "0")
    runner = AsyncMock()
    monkeypatch.setattr(review_jobs, "_index_runner", runner)
    assert await review_jobs.resume_once(BOT) == 1
    job = world.db.list_review_jobs()[0][0]
    assert (job.state, job.reason_code) == ("skipped", "auto_index_off")

    queue_index_retry("github", "acme", "app", limit)
    assert world.db.list_review_jobs()[1] == 1
    runner.assert_not_called()
    assert world.calls() == []


def test_a_setting_that_no_longer_exists_does_not_cost_the_others(world):
    world.db.set_setting(
        SETTINGS_KEY, json.dumps({"compare_bot": "a[bot]", "second_look": True, "local_only": True})
    )
    assert load_settings() == ClaudeSettings(local_only=True)


async def test_a_large_pull_request_is_covered_in_further_passes(world, monkeypatch):
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")
    monkeypatch.setitem(config_module._global_defaults, "filter", {"max_files": 2})
    await world.round()
    files = {f"app/part{i}.py": BAD for i in range(5)}
    number = world.github.open_change(APP, OWNER, files, title="Add parts")
    await world.round()

    first = next(j for j in world.jobs(number) if j.kind == "review")
    assert (first.state, first.reason_code) == ("incomplete", "files_skipped")
    assert state_of(world.db, "github", *APP.split("/"), number)["fully_reviewed"] is False

    while await review_jobs.resume_once(BOT):
        pass

    kinds = [(j.kind, j.state) for j in world.jobs(number)]
    assert kinds == [
        ("review_rest", "completed"),
        ("review_rest", "incomplete"),
        ("review", "incomplete"),
    ]
    state = state_of(world.db, "github", *APP.split("/"), number)
    assert state["fully_reviewed"] and state["files_not_reviewed"] == []
    assert {f["path"] for f in state["open_findings"]} == set(files)
    assert world.github.writes == []


async def test_a_file_too_large_by_itself_does_not_loop(world, monkeypatch):
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")
    await world.round()
    number = world.github.open_change(
        APP, OWNER, {"app/ok.py": BAD, "app/huge.py": "x = 1\n" * 40_000}, title="Add huge"
    )
    await world.round()
    assert await review_jobs.resume_once(BOT) == 0
    state = state_of(world.db, "github", *APP.split("/"), number)
    assert state["files_not_reviewed"] == ["app/huge.py"] and not state["fully_reviewed"]


async def test_a_review_waits_for_the_login(world, monkeypatch):
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")
    await world.round()
    sim_claude.control(world.claude, mode="not_logged_in")
    number = world.open_pr("early")
    await world.round()
    job = world.jobs(number)[0]
    assert (job.state, job.reason_code) == ("paused", "claude_not_logged_in")
    assert job.resume_at > job.created_at and await review_jobs.resume_once(BOT) == 0

    sim_claude.control(world.claude)
    world.db.update_review_job(job.id, resume_at=1.0)
    assert await review_jobs.resume_once(BOT) == 1
    assert world.db.get_review_job(job.id).state == "completed"

    sim_claude.control(world.claude, mode="not_logged_in")
    late = world.open_pr("late")
    monkeypatch.setattr(review_jobs, "LOGIN_PATIENCE", 0.0)
    await world.round()
    assert world.jobs(late)[0].state == "failed"


async def test_a_push_reviews_only_what_is_new_and_closes_what_it_fixed(world, monkeypatch):
    """Nothing is posted, so everything a later round knows comes from the ledger."""
    monkeypatch.setenv("MIRA_LOCAL_ONLY", "1")
    await world.round()
    number = world.github.open_change(
        APP, OWNER, {"app/a.py": BAD, "app/b.py": "x = 1\n"}, title="Add a"
    )
    await world.round()
    [finding] = state_of(world.db, "github", *APP.split("/"), number)["open_findings"]

    before = len(world.calls())
    world.github.commit_change(APP, number, {"app/b.py": "x = 2\n"})
    await world.round()
    calls = {c["kind"]: c["prompt"] for c in world.calls()[before:]}
    assert "x = 2" in calls["review"] and "return sum(values)" not in calls["review"]
    assert "return sum(values)" in calls["recheck"]
    assert state_of(world.db, "github", *APP.split("/"), number)["exit_code"] == 1

    world.github.commit_change(
        APP, number, {"app/a.py": "def mean(values):\n    return fmean(values)\n"}
    )
    await world.round()
    ledger = Ledger(world.db, "github", *APP.split("/"))
    assert ledger.get(finding["id"])["state"] == "fixed"
    assert state_of(world.db, "github", *APP.split("/"), number)["exit_code"] == 0
    assert world.github.writes == []
