"""Review job storage and its read/retry API."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.dashboard import api
from mira.dashboard.db import AppDatabase, redact
from tests.review_fakes import URL, make_db


@pytest.fixture(params=["sqlite", "postgres"])
def url(request, tmp_path):
    if request.param == "postgres":
        return request.getfixturevalue("postgres_url")
    return str(tmp_path / "jobs.db")


def add(db, **values):
    return db.create_review_job(**{"owner": "acme", "repo": "app", "pr_number": 1, **values})


def test_rows_survive_a_restart(url):
    job = add(AppDatabase(url, admin_password="x"), state="paused", resume_at=5.0)

    again = AppDatabase(url, admin_password="x").get_review_job(job.id)

    assert again == job


def test_list_filters_and_pages_newest_first(url):
    db = AppDatabase(url, admin_password="x")
    repo = f"r{add(db).id}"
    first = add(db, repo=repo, state="failed", created_at=1.0)
    second = add(db, repo=repo, pr_number=2, created_at=2.0)

    jobs, total = db.list_review_jobs(repo=repo, limit=1)
    assert ([j.id for j in jobs], total) == ([second.id], 2)
    jobs, _ = db.list_review_jobs(repo=repo, limit=1, offset=1)
    assert [j.id for j in jobs] == [first.id]
    assert db.list_review_jobs(repo=repo, state="failed")[1] == 1
    assert db.list_review_jobs(repo=repo, pr_number=2)[1] == 1


def test_unknown_field_is_refused(url):
    with pytest.raises(ValueError):
        add(AppDatabase(url, admin_password="x"), nonsense=1)


@pytest.mark.parametrize(
    "secret",
    [
        "sk-ant-api03-abc_DEF-123",
        "ghp_0123456789abcdef",
        "ghs_0123456789abcdef",
        "Bearer abc.def-ghi",
        "https://user:hunter2@example.com/x",
    ],
)
def test_reasons_are_redacted_and_capped(url, secret):
    db = AppDatabase(url, admin_password="x")
    job = add(db, reason=f"failed with {secret} " + "y" * 2000)

    assert len(job.reason) == 1000
    for part in ("api03", "0123456789", "abc.def", "hunter2"):
        assert part not in job.reason
    assert "[redacted]" in redact(secret)


def test_a_due_job_is_claimed_once(url):
    db = AppDatabase(url, admin_password="x")
    for job in db.list_review_jobs(state="paused", limit=200)[0]:
        db.update_review_job(job.id, state="skipped")
    due = add(db, state="paused", resume_at=10.0)
    later = add(db, state="paused", resume_at=100.0)
    others = [AppDatabase(url, admin_password="x") for _ in range(4)]

    with ThreadPoolExecutor(4) as pool:
        claims = list(pool.map(lambda d: d.claim_due_paused(50.0, limit=5), others))

    claimed = [job.id for batch in claims for job in batch]
    assert claimed.count(due.id) == 1 and later.id not in claimed
    row = db.get_review_job(due.id)
    assert (row.state, row.attempts) == ("running", 1)


def test_interrupted_rows_run_again_three_times_at_most(url):
    db = AppDatabase(url, admin_password="x")
    fresh = add(db, state="running", attempts=1)
    worn = add(db, state="running", attempts=3)

    db.requeue_interrupted(3)

    assert db.get_review_job(fresh.id).state == "queued"
    row = db.get_review_job(worn.id)
    assert (row.state, row.reason_code) == ("failed", "interrupted")


def test_a_newer_job_supersedes_waiting_ones(url):
    db = AppDatabase(url, admin_password="x")
    paused = add(db, state="paused", pr_number=9)
    index = add(db, state="paused", pr_number=9, kind="index")
    newer = add(db, state="running", pr_number=9)

    db.supersede_review_jobs("github", "acme", "app", 9, newer.id)

    assert db.get_review_job(paused.id).reason_code == "superseded"
    assert db.get_review_job(index.id).state == "paused"
    assert db.get_review_job(newer.id).state == "running"


def test_api_requires_login_and_admin_for_retry(tmp_path, monkeypatch):
    db = make_db(tmp_path, monkeypatch)
    app = FastAPI()
    api.register_dashboard(app)
    job = add(db, state="failed", pr_url=URL, attempts=3, reason="boom")
    client = TestClient(app)
    assert client.get("/api/review-jobs").status_code == 401

    client.cookies.set("mira_session", db.create_session(db.create_user("viewer", "pw").id))
    listed = client.get("/api/review-jobs", params={"repo": "acme/app", "pr": 1}).json()
    assert listed["total"] == 1 and listed["jobs"][0]["reason"] == "boom"
    assert client.get(f"/api/review-jobs/{job.id}").json()["state"] == "failed"
    assert client.get("/api/review-jobs/999").status_code == 404
    assert client.post(f"/api/review-jobs/{job.id}/retry").status_code == 403

    admin = db.create_user("boss", "pw", is_admin=True)
    client.cookies.set("mira_session", db.create_session(admin.id))
    retried = client.post(f"/api/review-jobs/{job.id}/retry").json()
    assert (retried["state"], retried["attempts"], retried["reason"]) == ("queued", 0, "")
    assert client.post(f"/api/review-jobs/{job.id}/retry").status_code == 409
