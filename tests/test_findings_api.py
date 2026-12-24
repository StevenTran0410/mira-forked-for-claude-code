"""The findings ledger over HTTP: the list, closing and reopening."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.evaluation import finding_id
from mira.ledger import Ledger
from mira.pr_status import state_of

ID = finding_id("a.py", "Loses a row", "rows[:-1]")


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    db = AppDatabase(url=str(tmp_path / "app.db"), admin_password="admin")
    monkeypatch.setattr(api, "_app_db", db)
    row = {
        "id": ID,
        "path": "a.py",
        "line": 4,
        "severity": "warning",
        "title": "Loses a row",
        "body": "Body.",
        "existing_code": "rows[:-1]",
        "verification": "confirmed",
    }
    job = db.create_review_job(
        owner="acme", repo="app", pr_number=1, head_sha="s1", state="completed"
    )
    db.set_review_report(job.id, {"findings": [row]})
    Ledger(db, "github", "acme", "app").record([row], source="pr", sha="s1", pr=1)
    Ledger(db, "github", "acme", "web").record([row], source="audit", sha="s1")
    return db


@pytest.fixture
def client(db):
    app = FastAPI()
    api.register_dashboard(app)
    client = TestClient(app)
    login = client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
    assert login.status_code == 200
    return client


def close(client, outcome, **values):
    body = {"owner": "acme", "repo": "app", "id": ID, "outcome": outcome, **values}
    return client.post("/api/findings/close", json=body)


def test_the_list_covers_every_repository_and_can_be_narrowed(client):
    assert {f["repo"] for f in client.get("/api/findings").json()} == {"app", "web"}
    [only] = client.get("/api/findings", params={"repo": "acme/web", "state": "open"}).json()
    assert (only["source"], only["id"], only["prs"]) == ("audit", ID, [])
    assert client.get("/api/findings", params={"state": "nonsense"}).status_code == 422


def test_closing_and_reopening_reach_the_merge_gate_and_the_evaluation(client, db):
    def gate():
        return state_of(db, "github", "acme", "app", 1)["exit_code"]

    assert gate() == 1
    assert close(client, "wrong", note="slicing is intended").status_code == 200
    assert gate() == 0 and len(db.finding_verdicts()) == 1
    [seen] = client.get("/api/review-jobs/1").json()["report"]["findings"]
    assert (seen["state"], seen["note"], seen["ledger_id"]) == (
        "dismissed",
        "slicing is intended",
        ID,
    )
    assert close(client, "reopen").status_code == 200
    assert gate() == 1 and db.finding_verdicts() == {}


def test_bad_requests_are_refused(client):
    assert close(client, "wrong", id="f" * 16).status_code == 404
    assert close(client, "deleted").status_code == 422
    client.cookies.clear()
    assert close(client, "wrong").status_code == 401
