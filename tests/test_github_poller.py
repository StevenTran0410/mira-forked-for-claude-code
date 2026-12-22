"""GitHub polling against a fake GitHub."""

from __future__ import annotations

import asyncio
import contextlib
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from mira.claude_code.settings import ClaudeSettings, save_settings
from mira.cli import main
from mira.config import load_config
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.platforms import review_jobs
from mira.platforms.github import poller as poller_module
from mira.platforms.github import webhook
from mira.platforms.github.poller import Poller, runtime_status
from mira.platforms.server import create_app
from tests.fakes.fake_github import FakeGitHub

REPO = "acme/widget"
HANDLERS = (
    "handle_pull_request",
    "handle_comment",
    "handle_pause_resume",
    "handle_thread_reject",
    "handle_pr_merged",
    "handle_pull_request_review",
    "handle_push_index",
)


class FakeAuth:
    def __init__(self) -> None:
        self.revoked: set[int] = set()

    def _generate_jwt(self) -> str:
        return "app-jwt"

    async def get_installation_token(self, installation_id: int) -> str:
        if installation_id in self.revoked:
            raise RuntimeError("token refused")
        return f"token-{installation_id}"

    async def get_bot_identity(self) -> str:
        return "mira-bot"


@pytest.fixture(params=["sqlite", "postgres"])
def db(request, tmp_path, monkeypatch):
    if request.param == "postgres":
        url = request.getfixturevalue("postgres_url")
    else:
        url = str(tmp_path / "app.db")
    database = AppDatabase(url, admin_password="test-password")
    monkeypatch.setattr(api, "_app_db", database)
    for name in list(poller_module._status):
        monkeypatch.setitem(poller_module._status, name, "" if name == "last_error" else None)
    return database


@pytest.fixture
def calls(monkeypatch):
    """Replace the handlers, so only polling, filtering and claims are under test."""
    seen: list[tuple[str, dict]] = []

    def recorder(name):
        async def handler(payload, *args, **kwargs):
            seen.append((name, payload))

        return handler

    for name in HANDLERS:
        monkeypatch.setattr(webhook, name, recorder(name))
    monkeypatch.setattr(webhook, "_count_files_for_repos", AsyncMock())
    monkeypatch.setattr(webhook, "_schedule_contributor_backfill", MagicMock())
    return seen


@pytest.fixture
def github():
    fake = FakeGitHub()
    fake.add_repo(REPO)
    return fake


def make_poller(github, auth=None) -> Poller:
    return Poller(auth or FakeAuth(), "mira", transport=github.transport(), sleep=AsyncMock())


@pytest.fixture
async def poller(db, github, calls):
    instance = make_poller(github)
    yield instance
    await instance.close()


async def run(poller, github, seconds: float = 120) -> None:
    github.tick(seconds)
    await poller.poll_round()
    await poller.tasks.drain()


def names(calls) -> list[str]:
    return [name for name, _ in calls]


def actions(calls) -> list[str]:
    return [p["action"] for name, p in calls if name == "handle_pull_request"]


async def test_first_poll_is_a_baseline(db, github, calls, poller):
    github.open_pr(REPO)
    github.comment(REPO, 1, "@mira review")
    await run(poller, github)
    await run(poller, github, 5)

    assert calls == []
    state = db.get_poll_state(REPO)
    assert state["pr:1"] == f"open {github.head_of(REPO, 1)}"
    assert state["default"] and state["cursor"]
    assert db.get_repo("acme", "widget").installation_id == 1


async def test_new_pr_new_commits_and_drafts(db, github, calls, poller):
    await run(poller, github)
    number = github.open_pr(REPO, draft=True)
    await run(poller, github)
    await run(poller, github, 5)
    assert actions(calls) == ["opened"]
    payload = calls[0][1]
    assert payload["installation"] == {"id": 1}
    assert payload["repository"]["owner"]["login"] == "acme"
    assert payload["pull_request"]["draft"] is True

    github.tick()
    github.commit_to_pr(REPO, number)
    latest = github.commit_to_pr(REPO, number)
    await run(poller, github)
    assert actions(calls) == ["opened", "synchronize"]
    assert calls[-1][1]["pull_request"]["head"]["sha"] == latest


async def test_comments(db, github, calls, poller):
    number = github.open_pr(REPO)
    issue = github.open_issue(REPO)
    github.comment(REPO, number, "@mira review")  # before the baseline
    await run(poller, github, 5)
    await run(poller, github, 5)

    github.comment(REPO, number, "@mira review")
    github.comment(REPO, number, "@mira help", "other[bot]", "Bot")
    github.comment(REPO, number, "no mention here")
    github.comment(REPO, issue, "@mira help")
    await run(poller, github, 5)
    await run(poller, github, 5)  # still inside the overlap

    assert names(calls) == ["handle_comment"]
    payload = calls[0][1]
    assert payload["issue"]["number"] == number
    assert payload["issue"]["title"] == "Change"
    assert payload["comment"]["user"]["login"] == "alice"


async def test_review_comments_and_reviews(db, github, calls, poller):
    number = github.open_pr(REPO)
    await run(poller, github)
    github.review_comment(REPO, number, "@mira reject")
    github.review(REPO, number, "bob")
    await run(poller, github, 5)
    await run(poller, github, 5)

    assert sorted(names(calls)) == ["handle_pull_request_review", "handle_thread_reject"]
    payloads = dict(calls)
    assert payloads["handle_thread_reject"]["comment"]["node_id"]
    assert payloads["handle_thread_reject"]["pull_request"]["number"] == number
    assert payloads["handle_pull_request_review"]["action"] == "submitted"


async def test_merge_close_and_reopen(db, github, calls, poller):
    merged = github.open_pr(REPO)
    reopened = github.open_pr(REPO)
    await run(poller, github)
    github.tick()
    github.commit_to_pr(REPO, reopened)
    await run(poller, github)

    github.close_pr(REPO, merged, merged_by="carol")
    github.close_pr(REPO, reopened)
    await run(poller, github)
    await run(poller, github, 5)
    assert names(calls) == ["handle_pull_request", "handle_pr_merged"]
    assert calls[-1][1]["sender"]["login"] == "carol"
    assert calls[-1][1]["pull_request"]["merged"] is True

    github.reopen_pr(REPO, reopened)
    await run(poller, github)
    assert actions(calls) == ["synchronize", "reopened"]  # same commit, reviewed again


async def test_pr_reopened_from_before_the_baseline(db, github, calls, poller):
    number = github.open_pr(REPO)
    github.close_pr(REPO, number)
    await run(poller, github)
    github.tick()
    github.reopen_pr(REPO, number)
    await run(poller, github)
    assert actions(calls) == ["reopened"]


async def test_push(db, github, calls, poller):
    await run(poller, github)
    head = github.push(
        REPO, [("added", "a.py"), ("removed", "app.py"), ("renamed", "c.py", "b.py")]
    )
    await run(poller, github)
    await run(poller, github)

    assert names(calls) == ["handle_push_index"]
    payload = calls[0][1]
    assert payload["after"] == head
    assert payload["ref"] == "refs/heads/main"
    assert payload["mira_full_reindex"] is False
    changes = payload["commits"][-1]
    assert changes == {"added": ["a.py", "c.py"], "modified": [], "removed": ["app.py", "b.py"]}


@pytest.mark.parametrize("force", [True, False])
async def test_push_that_cannot_be_listed_reindexes(db, github, calls, poller, force):
    await run(poller, github)
    files = [("added", "a.py")] if force else [("added", f"{i}.py") for i in range(301)]
    github.push(REPO, files, force=force)
    await run(poller, github)
    assert calls[0][1]["mira_full_reindex"] is True


async def test_full_reindex_reaches_the_indexer(db, monkeypatch):
    db.register_repo("acme", "widget", 1)
    db.set_repo_status("acme", "widget", "ready")
    index = AsyncMock()
    monkeypatch.setattr(webhook, "run_incremental_index", index)
    monkeypatch.setattr(webhook, "make_fetcher", MagicMock())
    payload = {
        "repository": {"owner": {"login": "acme"}, "name": "widget", "default_branch": "main"},
        "commits": [],
        "mira_full_reindex": True,
    }
    await webhook.handle_push_index(payload, FakeAuth(), "mira")
    assert index.await_args.kwargs == {"full": True}


async def test_webhook_and_polling_do_not_double(db, github, calls, poller):
    await run(poller, github)
    first = github.open_pr(REPO)
    comment_id = github.comment(REPO, first, "@mira review")

    def webhook_payloads():
        repo = github._repo(REPO)
        pr = github._pull(REPO, github.repos[REPO]["pulls"][first])
        comment = github._issue_comment(REPO, github.repos[REPO]["issue_comments"][0])
        return [
            ("pull_request", {"action": "opened", "repository": repo, "pull_request": pr}),
            (
                "issue_comment",
                {
                    "action": "created",
                    "repository": repo,
                    "issue": {"number": first, "pull_request": {}},
                    "comment": comment,
                },
            ),
        ]

    async def deliver():
        tasks = poller_module._Tasks()
        results = [
            await webhook.dispatch_github_event(event, payload, FakeAuth(), "mira", tasks)
            for event, payload in webhook_payloads()
        ]
        await tasks.drain()
        return results

    assert await deliver() == ["processing", "processing"]
    await run(poller, github, 5)
    assert sorted(names(calls)) == ["handle_comment", "handle_pull_request"]
    assert db.claim_event(f"comment:{comment_id}") is False

    # And the other way round: the poller saw it first.
    github.commit_to_pr(REPO, first)
    await run(poller, github, 5)
    assert await deliver() == ["duplicate", "duplicate"]
    assert len(calls) == 3


async def test_failed_handler_releases_its_claim(db, monkeypatch):
    monkeypatch.setattr(webhook, "create_provider", MagicMock(side_effect=RuntimeError("boom")))
    monkeypatch.setattr("mira.outbound_webhooks.dispatch_event", AsyncMock())
    payload = {
        "action": "opened",
        "repository": {"owner": {"login": "acme"}, "name": "widget", "full_name": REPO},
        "pull_request": {"number": 1, "head": {"sha": "abc"}},
    }
    assert db.claim_event(f"pr:{REPO}:1:abc")
    await webhook.handle_pull_request(payload, FakeAuth(), "mira")
    assert db.claim_event(f"pr:{REPO}:1:abc")  # a redelivery may run again


async def test_claim_is_kept_once_a_job_row_exists(db, monkeypatch):
    async def writes_row_then_fails(*args, **kwargs):
        db.create_review_job(owner="acme", repo="widget", pr_number=1)
        raise RuntimeError("boom")

    monkeypatch.setattr(webhook, "create_provider", MagicMock())
    monkeypatch.setattr(webhook, "run_pr_review", writes_row_then_fails)
    monkeypatch.setattr("mira.outbound_webhooks.dispatch_event", AsyncMock())
    payload = {
        "action": "opened",
        "repository": {"owner": {"login": "acme"}, "name": "widget", "full_name": REPO},
        "pull_request": {"number": 1, "head": {"sha": "abc"}},
    }
    db.claim_event(f"pr:{REPO}:1:abc")
    await webhook.handle_pull_request(payload, FakeAuth(), "mira")
    assert not db.claim_event(f"pr:{REPO}:1:abc")


async def test_restart_handles_what_happened_while_down(db, github, calls):
    first = make_poller(github)
    await run(first, github)
    number = github.open_pr(REPO)
    await run(first, github)
    await first.close()

    github.tick(86_400)
    github.commit_to_pr(REPO, number)
    github.comment(REPO, number, "@mira help")
    second = make_poller(github)
    await run(second, github, 3600)
    await second.close()

    assert actions(calls) == ["opened", "synchronize"]
    assert names(calls).count("handle_comment") == 1


async def test_crash_between_claim_and_job_is_offered_once(db, github, calls):
    first = make_poller(github)
    await run(first, github)
    github.open_pr(REPO)
    await run(first, github)  # claimed and recorded; the stub writes no job row
    await first.close()

    for _ in range(2):
        restarted = make_poller(github)
        restarted._started = time.time() + 5
        await run(restarted, github)
        await run(restarted, github)
        await restarted.close()
    assert actions(calls) == ["opened", "opened"]


async def test_crash_recovery_leaves_reviewed_and_recorded_prs_alone(db, github, calls):
    first = make_poller(github)
    await run(first, github)
    number = github.open_pr(REPO)
    await run(first, github)
    db.create_review_job(
        owner="acme",
        repo="widget",
        pr_number=number,
        head_sha=github.head_of(REPO, number),
        state="completed",
    )
    await first.close()

    poller = restarted(github)
    await run(poller, github)
    await poller.close()
    assert actions(calls) == ["opened"]
    # The job row has it now, so no webhook redelivery may run it again.
    assert not db.claim_event(f"pr:{REPO}:{number}:{github.head_of(REPO, number)}")


async def test_rate_limit_pauses_and_loses_nothing(db, github, calls, poller):
    await run(poller, github)
    cursor = db.get_poll_state(REPO)["cursor"]
    github.open_pr(REPO)
    github.fail(
        "/pulls",
        403,
        headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(github.now) + 920)},
    )
    github.tick()
    with pytest.raises(poller_module.RateLimited):
        await poller.poll_round()

    assert runtime_status()["rate_limited_until"] > time.time() + 700
    assert db.get_poll_state(REPO)["cursor"] == cursor
    sent = len(github.requests)
    with pytest.raises(poller_module.RateLimited):
        await poller.poll_round()
    assert len(github.requests) == sent  # nothing is sent while paused

    poller._paused_until = 0
    await run(poller, github)
    assert actions(calls) == ["opened"]


async def test_retry_after_pauses(db, github, calls, poller):
    github.fail("/app/installations", 429, headers={"retry-after": "120"})
    with pytest.raises(poller_module.RateLimited):
        await poller.poll_round()
    assert 100 < poller._paused_until - time.time() <= 120


async def test_server_errors_are_retried_and_isolated(db, github, calls, poller):
    github.add_repo("acme/other")
    await run(poller, github)
    github.open_pr(REPO)
    github.fail(f"/repos/{REPO}/pulls", 502, times=2)
    await run(poller, github)
    assert actions(calls) == ["opened"]

    cursor = db.get_poll_state(REPO)["cursor"]
    other = db.get_poll_state("acme/other")["cursor"]
    github.open_pr(REPO)
    github.fail(f"/repos/{REPO}/pulls", 502, times=99)
    await run(poller, github)
    assert db.get_poll_state(REPO)["cursor"] == cursor
    assert db.get_poll_state("acme/other")["cursor"] != other
    assert "502" in poller._errors[-1] and "token-" not in poller._errors[-1]


async def test_removed_and_archived_repos(db, github, calls):
    auth = FakeAuth()
    poller = make_poller(github, auth)
    github.add_repo("acme/old", archived=True)
    github.add_repo("globex/app", installation=2)
    await run(poller, github)
    assert sorted(db.list_poll_repos()) == [REPO, "globex/app"]

    auth.revoked.add(2)  # a failed listing proves nothing
    github.remove_repo(REPO)
    await run(poller, github)
    assert sorted(db.list_poll_repos()) == [REPO, "globex/app"]

    auth.revoked.clear()
    await run(poller, github)
    assert db.list_poll_repos() == ["globex/app"]
    await poller.close()


async def test_pagination_and_etags(db, github, calls, poller):
    for _ in range(105):
        github.open_pr(REPO)
    await run(poller, github)
    assert len([k for k in db.get_poll_state(REPO) if k.startswith("pr:")]) == 105
    github.statuses.clear()
    await run(poller, github)
    await run(poller, github)
    assert 304 in github.statuses
    assert calls == []


async def test_toggling_needs_no_restart(db, github, calls, poller, monkeypatch):
    monkeypatch.delenv("MIRA_POLLING", raising=False)
    assert await poller.step() == 60
    assert github.requests == []

    save_settings(ClaudeSettings(polling_enabled=True, polling_interval_seconds=90))
    assert await poller.step() == 90
    assert db.list_poll_repos() == [REPO]
    assert runtime_status()["repos_watched"] == 1

    save_settings(ClaudeSettings(polling_enabled=False))
    sent = len(github.requests)
    await poller.step()
    assert len(github.requests) == sent


async def test_slow_review_does_not_block_polling(db, github, calls, poller, monkeypatch):
    release = asyncio.Event()

    async def slow(*args, **kwargs):
        await release.wait()

    monkeypatch.setattr(webhook, "handle_pull_request", slow)
    await run(poller, github)
    github.open_pr(REPO)
    github.tick()
    await asyncio.wait_for(poller.poll_round(), 5)
    github.comment(REPO, 1, "@mira help")
    await asyncio.wait_for(poller.poll_round(), 5)
    await asyncio.sleep(0.05)
    assert names(calls) == ["handle_comment"]
    assert poller.tasks.running
    await asyncio.wait_for(poller.close(), 5)
    assert not poller.tasks.running


def test_env_turns_polling_on(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MIRA_POLLING", "1")
    monkeypatch.setenv("MIRA_POLLING_INTERVAL", "45")
    config = load_config()
    assert (config.polling.enabled, config.polling.interval_seconds) == (True, 45)


def test_serve_without_webhook_secret_polls(db, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MIRA_POLLING", "1")
    monkeypatch.delenv("MIRA_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr("uvicorn.run", MagicMock())
    args = ["serve", "--app-id", "1", "--private-key", "pem", "--bot-name", "mira"]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert "GitHub mode: polling every 60s (no webhook secret" in result.output


def test_status_route_and_missing_webhook_secret(db, monkeypatch):
    monkeypatch.delenv("MIRA_POLLING", raising=False)
    client = TestClient(create_app(FakeAuth(), None, "mira"))
    assert client.post("/github/webhook", content=b"{}").status_code == 404
    assert client.get("/api/polling/status").status_code == 401
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password"})
    body = client.get("/api/polling/status").json()
    assert body["enabled"] is False
    assert body["interval_seconds"] == 60
    assert set(body) >= {"last_round_at", "last_error", "repos_watched", "rate_limited_until"}


async def test_waiting_job_respects_the_pause_label(db, monkeypatch):
    job = db.create_review_job(
        owner="acme", repo="widget", pr_number=1, pr_url="u", state="running"
    )
    provider = MagicMock()
    provider.get_pr_info = AsyncMock(
        return_value=MagicMock(state="open", labels=["mira-paused"], head_sha="abc")
    )
    monkeypatch.setitem(review_jobs._provider_factories, "github", lambda o, r: provider)
    run_job = AsyncMock()
    monkeypatch.setattr(review_jobs, "run_job", run_job)
    await review_jobs.run_claimed_job(job, "mira")

    done = db.get_review_job(job.id)
    assert (done.state, done.reason_code) == ("skipped", "paused_label")
    run_job.assert_not_awaited()


async def test_local_server_with_app_auth_and_provider(db, calls, monkeypatch):
    """The same fake over real HTTP, for MIRA_GITHUB_API_URL."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from mira.platforms.github import auth as auth_module
    from mira.providers import create_provider
    from mira.providers import github as provider_module

    github = FakeGitHub()
    github.add_repo(REPO)
    url = github.serve(18000)
    try:
        for module in (auth_module, poller_module, provider_module):
            monkeypatch.setattr(module, "_GITHUB_API_URL", url)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        app_auth = auth_module.GitHubAppAuth("1", key.decode())
        poller = Poller(app_auth, "mira")
        await run(poller, github)
        number = github.open_pr(REPO, labels=("mira-paused",))
        github.open_pr(REPO)
        await run(poller, github)
        await poller.close()

        assert actions(calls) == ["opened"]  # the labelled one is skipped by dispatch
        provider = create_provider("github", "token-1")
        info = await provider.get_pr_info(f"https://github.com/{REPO}/pull/{number}")
        assert info.labels == ["mira-paused"]
        await provider.post_comment(info, "hello")
        assert github.repos[REPO]["issue_comments"][-1]["body"] == "hello"
    finally:
        github.close()


def restarted(github, auth=None) -> Poller:
    poller = make_poller(github, auth)
    poller._started = time.time() + 5
    return poller


async def test_secondary_limit_without_headers_pauses(db, github, calls, poller):
    github.fail("/pulls", 403, message="You have exceeded a secondary rate limit.")
    with pytest.raises(poller_module.RateLimited):
        await poller.poll_round()
    assert 30 < poller._paused_until - time.time() <= 60


async def test_failed_dispatch_keeps_the_cursor(db, github, calls, poller, monkeypatch):
    await run(poller, github)
    number = github.open_pr(REPO)
    await run(poller, github)
    cursor = db.get_poll_state(REPO)["cursor"]
    github.comment(REPO, number, "@mira help")
    real = poller_module.dispatch_github_event
    monkeypatch.setattr(
        poller_module, "dispatch_github_event", AsyncMock(side_effect=RuntimeError("x"))
    )
    await run(poller, github)
    assert db.get_poll_state(REPO)["cursor"] == cursor
    monkeypatch.setattr(poller_module, "dispatch_github_event", real)
    await run(poller, github)
    assert names(calls).count("handle_comment") == 1


async def test_refused_token_is_dropped(db, github, calls):
    auth = FakeAuth()
    auth.forget_token = MagicMock()
    poller = make_poller(github, auth)
    await run(poller, github)
    github.fail(f"/repos/{REPO}/pulls", 401)
    await run(poller, github)
    auth.forget_token.assert_called_with(1)
    await poller.close()


async def test_force_push_back_is_indexed_again(db, github, calls, poller):
    await run(poller, github)
    first = github.push(REPO, [("added", "a.py")])
    await run(poller, github)
    github.push(REPO, [("added", "b.py")])
    await run(poller, github)
    del github.repos[REPO]["history"][-1]  # forced back to the first push
    await run(poller, github)

    pushed = [p["after"] for name, p in calls if name == "handle_push_index"]
    assert len(pushed) == 3
    assert pushed[0] == pushed[2] == first


async def test_renamed_repo_keeps_its_state(db, github, calls, poller, monkeypatch):
    renamed = AsyncMock()
    monkeypatch.setattr(poller_module, "handle_repo_renamed", renamed, raising=False)
    await run(poller, github)
    github.rename_repo(REPO, "acme/gadget")
    github.open_pr("acme/gadget")
    await run(poller, github)

    assert actions(calls) == ["opened"]
    assert db.list_poll_repos() == ["acme/gadget"]
    assert renamed.await_args.args[0]["changes"]["repository"]["name"]["from"] == "widget"


async def test_long_gap_is_a_new_baseline(db, github, calls, poller):
    number = github.open_pr(REPO)
    await run(poller, github)
    github.comment(REPO, number, "@mira help")
    await run(poller, github, 31 * 86400)
    assert calls == []
    github.comment(REPO, number, "@mira help")
    await run(poller, github)
    assert names(calls) == ["handle_comment"]


async def test_back_on_after_days_reviews_only_the_newest_head(db, github, calls, poller):
    await run(poller, github)
    number = github.open_pr(REPO)
    github.commit_to_pr(REPO, number)
    latest = github.commit_to_pr(REPO, number)
    github.comment(REPO, number, "@mira help")
    await run(poller, github, 3 * 86400)
    assert actions(calls) == ["opened"]
    assert calls[0][1]["pull_request"]["head"]["sha"] == latest
    assert names(calls).count("handle_comment") == 1


async def test_cut_off_comment_is_offered_once(db, github, calls):
    first = make_poller(github)
    await run(first, github)
    number = github.open_pr(REPO)
    await run(first, github)
    github.comment(REPO, number, "@mira why?")
    await run(first, github)  # the stub never finishes, like a killed handler
    await first.close()
    calls.clear()

    for _ in range(2):
        poller = restarted(github)
        await run(poller, github)
        await run(poller, github)
        await poller.close()
    assert names(calls).count("handle_comment") == 1


def real_handlers(monkeypatch) -> None:
    monkeypatch.setattr(webhook, "_count_files_for_repos", AsyncMock())
    monkeypatch.setattr(webhook, "_schedule_contributor_backfill", MagicMock())
    monkeypatch.setattr("mira.outbound_webhooks.dispatch_event", AsyncMock())


async def test_finished_handler_is_not_offered_again(db, github, monkeypatch):
    real_handlers(monkeypatch)
    run_command = AsyncMock()
    monkeypatch.setattr(webhook, "run_pr_command", run_command)
    monkeypatch.setattr(webhook, "run_pr_review", AsyncMock())
    number = github.open_pr(REPO)
    first = make_poller(github)
    await run(first, github)
    github.comment(REPO, number, "@mira why?")
    await run(first, github)
    await first.close()
    poller = restarted(github)
    await run(poller, github)
    await poller.close()
    assert run_command.await_count == 1


async def test_failed_handler_is_tried_once_more(db, github, monkeypatch):
    real_handlers(monkeypatch)
    create = MagicMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(webhook, "create_provider", create)
    poller = make_poller(github)
    await run(poller, github)
    github.open_pr(REPO)
    for _ in range(4):
        await run(poller, github)
    await poller.close()
    assert create.call_count == 2


@pytest.mark.parametrize("actor, runs", [("alice", 1), (None, 0)])
async def test_pause_label_only_stops_automatic_reviews(db, monkeypatch, actor, runs):
    provider = MagicMock()
    provider.get_pr_info = AsyncMock(
        return_value=MagicMock(state="open", labels=["mira-paused"], head_sha="abc")
    )
    monkeypatch.setitem(review_jobs._provider_factories, "github", lambda o, r: provider)
    monkeypatch.setattr(review_jobs, "check_pr", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(review_jobs.review_tracker, "try_start", lambda *a: False)
    await review_jobs.run_job(  # busy, so it waits
        provider,
        platform="github",
        owner="acme",
        repo="widget",
        number=1,
        pr_url="u",
        bot_name="mira",
        make_engine=MagicMock(),
        actor=actor,
    )
    (job,), _ = db.list_review_jobs(state="paused")
    run_job = AsyncMock(return_value=None)
    monkeypatch.setattr(review_jobs, "run_job", run_job)
    await review_jobs.run_claimed_job(job, "mira")
    assert run_job.await_count == runs


@pytest.mark.parametrize("hours", [5, -5])
async def test_app_auth_survives_a_wrong_pc_clock(hours, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from mira.platforms.github import auth as auth_module

    github = FakeGitHub()
    github.add_repo(REPO)
    github.check_jwt = True
    github.now = time.time() - hours * 3600
    url = github.serve(18010)
    monkeypatch.setattr(auth_module, "_GITHUB_API_URL", url)
    monkeypatch.setattr(poller_module, "_GITHUB_API_URL", url)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    try:
        app_auth = auth_module.GitHubAppAuth("1", key.decode())
        poller = Poller(app_auth, "mira")
        assert [i["id"] for i in await poller._installations()] == [1]
        assert await app_auth.get_installation_token(1) == "token-1"
        assert await app_auth.get_app_slug() == "mira-bot"
        await poller.close()
    finally:
        github.close()


async def test_empty_repository_is_indexed_on_its_first_push(db, github, calls, poller):
    github.add_repo("acme/new", empty=True)
    await run(poller, github)
    github.push("acme/new", [("added", "a.py")])
    await run(poller, github)
    assert names(calls) == ["handle_push_index"]
    assert calls[0][1]["mira_full_reindex"] is True


async def test_stopping_asks_again_when_a_cancel_is_lost(monkeypatch):
    # httpx can swallow a cancel that lands while it connects; the server then never stopped.
    monkeypatch.setattr(poller_module, "CANCEL_RETRY", 0.05)

    async def stubborn() -> None:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(3600)
        await asyncio.sleep(3600)

    tasks = poller_module._Tasks()
    tasks.add_task(stubborn)
    await asyncio.sleep(0)

    async with asyncio.timeout(2):
        await tasks.cancel()

    assert not tasks.running


async def test_a_second_cancel_does_not_abandon_the_reviews_still_cleaning_up(monkeypatch):
    monkeypatch.setattr(poller_module, "CANCEL_RETRY", 0.05)
    cleaned: list[bool] = []

    async def handler() -> None:
        try:
            await asyncio.sleep(3600)
        finally:
            cleanup = asyncio.ensure_future(asyncio.sleep(0.3))
            while not cleanup.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(cleanup)
            cleaned.append(True)

    async def step(self) -> float:
        self.tasks.add_task(handler)
        return 3600

    monkeypatch.setattr(poller_module.Poller, "step", step)
    loop = asyncio.create_task(poller_module.run_forever(MagicMock(), "mira-bot"))
    await asyncio.sleep(0.05)

    async with asyncio.timeout(5):
        await poller_module.cancel_and_wait([loop])

    assert cleaned == [True]


async def test_old_events_are_pruned_while_polling_is_off(db, poller, monkeypatch):
    monkeypatch.delenv("MIRA_POLLING", raising=False)
    db.claim_event("old", "pull_request", "{}")
    db._write("UPDATE handled_events SET at = 0, state = 'done'")
    await poller.step()
    assert db.claim_event("old")
