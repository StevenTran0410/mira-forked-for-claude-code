"""Dashboard routes for Claude settings and status, repo engine and job summary."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.claude_code.pause import get_pause, set_pause
from mira.claude_code.types import RunnerStatus
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.dashboard.routers import claude as routes
from mira.error_messages import LLM_ERROR_MESSAGES
from mira.index.store import IndexStore
from mira.platforms.webhook_skips import _POLICY_SKIPS
from tests.review_fakes import URL, make_db


@pytest.fixture(params=["sqlite", "postgres"])
def url(request, tmp_path):
    if request.param == "postgres":
        return request.getfixturevalue("postgres_url")
    return str(tmp_path / "app.db")


PR = {"owner": "acme", "repo": "app"}


class Runner:
    calls = 0

    async def status(self) -> RunnerStatus:
        Runner.calls += 1
        return RunnerStatus(installed=True, version="2.1.0", logged_in=True)


@pytest.fixture(autouse=True)
def fake_runner(monkeypatch):
    Runner.calls = 0
    monkeypatch.setattr(routes, "_status_cache", None)
    monkeypatch.setattr(routes, "get_runner", lambda config: Runner())


def client_for(db: AppDatabase, *, admin: bool) -> TestClient:
    app = FastAPI()
    api.register_dashboard(app)
    client = TestClient(app)
    name = "boss" if admin else "viewer"
    user = db.create_user(name, "pw", is_admin=admin)
    client.cookies.set("mira_session", db.create_session(user.id))
    return client


def test_settings_need_login_and_admin_to_change(tmp_path, monkeypatch):
    db = make_db(tmp_path, monkeypatch)
    app = FastAPI()
    api.register_dashboard(app)
    assert TestClient(app).get("/api/claude/settings").status_code == 401
    viewer = client_for(db, admin=False)
    assert viewer.get("/api/claude/settings").status_code == 200
    assert viewer.put("/api/claude/settings", json={"effort": "low"}).status_code == 403
    assert viewer.post("/api/claude/pause/clear").status_code == 403
    assert viewer.put("/api/repos/acme/app/review-engine", json={"engine": ""}).status_code == 403


def test_settings_show_their_source_and_null_clears(tmp_path, monkeypatch):
    client = client_for(make_db(tmp_path, monkeypatch), admin=True)
    body = client.get("/api/claude/settings").json()
    assert body["source"]["effort"] == "config"
    assert body["effective"]["effort"] == "medium"
    assert body["facts"]["auth_mode"] == "subscription"
    assert body["facts"]["effort_values"] == ["low", "medium", "high", "xhigh", "max"]

    client.put("/api/claude/settings", json={"effort": "high", "account": "octocat"})
    body = client.put("/api/claude/settings", json={"review_model": "opus"}).json()
    assert body["effective"]["effort"] == "high"
    assert body["source"]["account"] == "dashboard"
    assert body["effective"]["review_model"] == "opus"

    body = client.put("/api/claude/settings", json={"effort": None}).json()
    assert (body["effective"]["effort"], body["source"]["effort"]) == ("medium", "config")
    assert body["effective"]["account"] == "octocat"


@pytest.mark.parametrize(
    "change",
    [
        {"oauth_token": "sk-ant-oat01-" + "a" * 40},
        {"api_key": "x"},
        {"auth_mode": "api_key"},
        {"review_model": "gpt-4"},
        {"effort": "extreme"},
        {"review_max_turns": 1},
        {"account": "not a login"},
    ],
)
def test_invalid_settings_are_refused_without_echoing_them(tmp_path, monkeypatch, change):
    db = make_db(tmp_path, monkeypatch)
    client = client_for(db, admin=True)
    response = client.put("/api/claude/settings", json=change)
    assert response.status_code == 400
    (value,) = change.values()
    if isinstance(value, str) and len(value) > 3:
        assert value not in response.text
    assert not db.get_setting("claude_settings")


def test_status_is_cached_and_carries_the_pause(tmp_path, monkeypatch):
    client = client_for(make_db(tmp_path, monkeypatch), admin=False)
    first = client.get("/api/claude/status").json()
    assert (first["installed"], first["logged_in"], first["pause"]) == (True, True, None)
    assert first["in_use"] is False
    set_pause(time.time() + 600, "limit reached")
    second = client.get("/api/claude/status").json()
    assert second["pause"]["message"] == "limit reached"
    assert Runner.calls == 1


def test_a_hanging_runner_is_reported_not_waited_for(tmp_path, monkeypatch):
    class Hanging:
        async def status(self):
            import asyncio

            await asyncio.sleep(30)

    client = client_for(make_db(tmp_path, monkeypatch), admin=False)
    monkeypatch.setattr(routes, "get_runner", lambda config: Hanging())
    monkeypatch.setattr(routes, "_STATUS_TIMEOUT", 0.05)
    body = client.get("/api/claude/status").json()
    assert body["installed"] is False and "timed out" in body["error"]


def test_resume_now_clears_the_pause_and_makes_limited_jobs_due(url, monkeypatch):
    db = AppDatabase(url=url, admin_password="synthetic")
    monkeypatch.setattr(api, "_app_db", db)
    later = time.time() + 3600
    limited = db.create_review_job(**PR, state="paused", reason_code="usage_limit", resume_at=later)
    busy = db.create_review_job(**PR, state="paused", reason_code="busy", resume_at=later)
    set_pause(later, "limit")
    client = client_for(db, admin=True)

    assert client.post("/api/claude/pause/clear").json() == {"jobs_due": 1}
    assert get_pause() is None
    assert db.get_review_job(limited.id).resume_at <= time.time()
    assert db.get_review_job(busy.id).resume_at == later


def test_summary_counts_states_and_usage_per_window(url, monkeypatch):
    db = AppDatabase(url=url, admin_password="synthetic")
    monkeypatch.setattr(api, "_app_db", db)
    now = time.time()
    for days, state in ((0, "completed"), (0, "running"), (3, "failed"), (20, "completed")):
        db.create_review_job(
            **PR,
            state=state,
            created_at=now - days * 86400,
            input_tokens=100,
            output_tokens=10,
            cache_read_tokens=5,
            cost_usd=0.25,
            model_calls=2,
        )
    db.create_review_job(**PR, state="queued", created_at=now - 90 * 86400)
    body = client_for(db, admin=False).get("/api/review-jobs/summary").json()

    day, week, month = (body["windows"][k] for k in ("24h", "7d", "30d"))
    assert (day["jobs"], week["jobs"], month["jobs"]) == (2, 3, 4)
    assert day["states"] == {"completed": 1, "running": 1}
    assert (month["input_tokens"], month["output_tokens"], month["model_calls"]) == (400, 40, 8)
    assert (month["cache_read_tokens"], month["cost_usd"]) == (20, 1.0)
    assert body["active"] == 2


def test_repo_engine_is_saved_and_resolved(tmp_path, monkeypatch):
    db = make_db(tmp_path, monkeypatch)
    client = client_for(db, admin=True)
    path = "/api/repos/acme/app/review-engine"
    assert client.get(path).json() == {
        "engine": "",
        "effective": "builtin",
        "default": "builtin",
        "platform": "github",
    }
    saved = client.put(path, json={"engine": "claude_code"}).json()
    assert (saved["engine"], saved["effective"]) == ("claude_code", "claude_code")
    assert db.get_repo("acme", "app").review_engine == "claude_code"
    client.put("/api/claude/settings", json={"engine": "claude_code"})
    inherited = client.put(path, json={"engine": ""}).json()
    assert (inherited["engine"], inherited["effective"]) == ("", "claude_code")
    assert client.put(path, json={"engine": "other"}).status_code == 422
    assert client.get("/api/repos/acme/missing/review-engine").status_code == 404


def test_job_detail_has_the_findings_of_that_run_only(tmp_path, monkeypatch):
    db = make_db(tmp_path, monkeypatch)
    now = time.time()
    job = db.create_review_job(
        owner="acme",
        repo="app",
        pr_number=1,
        pr_url=URL,
        state="completed",
        started_at=now - 60,
        finished_at=now + 60,
    )
    store = IndexStore.open("acme", "app")
    for created_at, title in ((now - 3600, "older run"), (now, "this run")):
        event = store.record_review(1, "t", URL, 1, 0, 1, created_at=created_at)
        comment = {"path": "a.py", "line": 3, "title": title, "severity": 4}
        store.add_review_comments(event.id, 1, URL, [comment])
    store.close()
    client = client_for(db, admin=False)

    findings = client.get(f"/api/review-jobs/{job.id}").json()["findings"]
    assert [(f["path"], f["line"], f["title"]) for f in findings] == [("a.py", 3, "this run")]
    # Reviews store the number; the page shows and colours the name.
    assert findings[0]["severity"] == "blocker"
    waiting = db.create_review_job(owner="acme", repo="app", pr_number=1, state="queued")
    assert client.get(f"/api/review-jobs/{waiting.id}").json()["findings"] is None


def test_every_reason_code_has_a_human_text():
    source = Path(__file__).parents[1] / "ui" / "mira" / "src" / "lib" / "review-text.ts"
    text = source.read_text(encoding="utf-8")
    codes = set(LLM_ERROR_MESSAGES) | set(_POLICY_SKIPS.values())
    codes |= {
        "usage_limit",
        "busy",
        "superseded",
        "subscription_account_missing",
        "subscription_author",
        "repo_removed",
        "interrupted",
        "no_provider",
        "no_index_runner",
        "no_remaining",
        "pr_closed",
        "paused_label",
        "already_reviewed",
        "permission_check_failed",
        "all_chunks_failed",
        "delivery_failed",
        "walkthrough_not_posted",
        "chunks_failed",
        "security_failed",
        "skipped",
        "merge_conflict",
        "empty_diff",
        "no_new_commits",
        "no_reviewable_files",
        "all_filtered",
        "size_limits",
        "provider_error",
        "config_error",
        "internal_error",
    }
    missing = sorted(c for c in codes if f"\n  {c}: " not in text)
    assert not missing


def test_parallel_requests_can_share_the_sqlite_connection(tmp_path):
    db = AppDatabase(str(tmp_path / "app.db"))
    db.set_setting("bot_name", "x")
    with ThreadPoolExecutor(8) as pool:
        reads = list(pool.map(lambda _: db.get_setting("bot_name"), range(20_000)))
    assert set(reads) == {"x"}


def test_a_question_cannot_be_retried_as_a_review(tmp_path, monkeypatch):
    db = make_db(tmp_path, monkeypatch)
    job = db.create_review_job(**PR, pr_number=1, pr_url=URL, kind="ask", state="skipped")
    client = client_for(db, admin=True)

    assert client.post(f"/api/review-jobs/{job.id}/retry").status_code == 409
    assert db.get_review_job(job.id).state == "skipped"


def test_no_get_route_returns_a_secret(tmp_path, monkeypatch):
    db = make_db(tmp_path, monkeypatch)
    app = FastAPI()
    api.register_dashboard(app)
    client = TestClient(app)
    admin = db.create_user("boss", "pw", is_admin=True)
    client.cookies.set("mira_session", db.create_session(admin.id))
    names = (
        "MIRA_GITHUB_PRIVATE_KEY",
        "MIRA_WEBHOOK_SECRET",
        "MIRA_RUNNER_SECRET",
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "MIRA_GITLAB_TOKEN",
        "ADMIN_PASSWORD",
    )
    secrets = [f"planted-{name}" for name in names]
    for name, value in zip(names, secrets, strict=True):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("MIRA_GITHUB_APP_ID", "1")
    secrets += [row[0] for row in db._sqlite_conn.execute("SELECT password_hash FROM users")]
    token = "sk-ant-oat01-" + "a" * 40
    secrets.append(token)
    set_pause(time.time() + 600, f"limit {token}")
    job = db.create_review_job(**PR, pr_number=1, state="failed", reason=f"boom {token}")
    values = {"owner": "acme", "repo": "app", "job_id": job.id, "pr_number": 1}
    values |= {"webhook_id": "none", "login": "x", "rule_id": 1, "book_id": 1, "audit_id": 1}

    checked = 0
    for route in api.router.routes + app.routes:
        path = getattr(route, "path", "")
        # The event stream never ends.
        if not path.startswith("/api/") or path == "/api/events":
            continue
        if "GET" not in getattr(route, "methods", ()):
            continue
        url = path.replace(":path}", "}").format_map(values)
        response = client.get(url)
        checked += 1
        assert not [s for s in secrets if s in response.text], url
    assert checked > 40
