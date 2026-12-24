"""Knowledge routes: books, audits, export and starting a job. No model runs."""

from __future__ import annotations

import io
import sys
import zipfile
from types import ModuleType

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import mira.kb
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.kb.types import (
    AuditFinding,
    AuditReport,
    AuditUnit,
    Book,
    Diagram,
    DiagramEdge,
    DiagramNode,
    Page,
    Section,
    Statement,
)

BOOK = Book(
    owner="acme",
    repo="widgets",
    commit="a" * 40,
    pages=[
        Page(
            slug="overview",
            title="Overview",
            sections=[
                Section(
                    heading="Start",
                    statements=[
                        Statement(text="Kept", status="proven"),
                        Statement(text="Read", status="quoted"),
                        Statement(text="Wrong", status="rejected"),
                    ],
                )
            ],
            diagrams=[
                Diagram(
                    kind="flow",
                    title="Flow",
                    nodes=[DiagramNode(id="a", label="A"), DiagramNode(id="b", label="B")],
                    edges=[
                        DiagramEdge(source="a", target="b", status="proven"),
                        DiagramEdge(source="b", target="a", status="rejected"),
                    ],
                )
            ],
        ),
        Page(slug="old", title="Old", state="stale"),
    ],
)

AUDIT = AuditReport(
    owner="acme",
    repo="widgets",
    units=[
        AuditUnit(module="a", paths=["a.py"], risk=2, lines=100, state="covered"),
        AuditUnit(module="b", paths=["b.py"], risk=1, lines=40, state="failed"),
        AuditUnit(module="c", paths=["c.py"], risk=1, lines=10),
        AuditUnit(module="skipped: test", paths=["t.py", "u.py"], risk=0, state="skipped"),
    ],
    findings=[
        AuditFinding(
            fingerprint=str(i),
            path="a.py",
            line=1,
            severity="blocker",
            title="t",
            body="b",
            quote="q",
            verdict=verdict,  # type: ignore[arg-type]
        )
        for i, verdict in enumerate(("confirmed", "rejected"))
    ],
)


class FakeStore:
    rows = {
        i: {
            "id": i,
            "kind": kind,
            "platform": "github",
            "owner": "acme",
            "repo": "widgets",
            "commit": "a" * 40,
            "created_at": float(i),
            "body": body.model_dump(),
        }
        for i, (kind, body) in enumerate((("book", BOOK), ("book", BOOK), ("audit", AUDIT)), 1)
    }

    def get(self, knowledge_id):
        return self.rows.get(knowledge_id)

    def list(self, kind):
        return [r for r in reversed(self.rows.values()) if r["kind"] == kind]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setattr("mira.kb.store.KnowledgeStore", FakeStore)
    app = FastAPI()
    monkeypatch.setattr(api, "_app_db", AppDatabase(url="", admin_password="admin"))
    api.register_dashboard(app)
    client = TestClient(app)
    login = client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
    assert login.status_code == 200
    return client


@pytest.fixture
def jobs(monkeypatch):
    fake = ModuleType("mira.kb.jobs")

    class StartRefused(Exception):
        pass

    fake.StartRefused = StartRefused
    fake.calls = []

    def start(kind, **kwargs):
        if kwargs["repo"] == "busy":
            raise StartRefused("A job is already running")
        fake.calls.append((kind, kwargs))
        return 7

    fake.start = start
    monkeypatch.setitem(sys.modules, "mira.kb.jobs", fake)
    monkeypatch.setattr(mira.kb, "jobs", fake, raising=False)
    return fake


def test_requires_a_session(client):
    client.cookies.clear()
    assert client.get("/api/knowledge/books").status_code == 401


def test_lists_the_newest_book_of_each_repository(client):
    (book,) = client.get("/api/knowledge/books").json()
    assert book["id"] == 2
    assert (book["statements"], book["checked"], book["quoted"], book["rejected"]) == (2, 1, 1, 1)
    assert (book["pages"], book["stale_pages"], book["origin"]) == (2, 1, "generated")


def test_book_leaves_out_rejected_and_adds_mermaid(client):
    data = client.get("/api/knowledge/books/1").json()
    page = data["book"]["pages"][0]
    assert [s["text"] for s in page["sections"][0]["statements"]] == ["Kept", "Read"]
    assert len(page["diagrams"][0]["edges"]) == 1
    assert page["diagrams"][0]["mermaid"].startswith("flowchart")
    assert data["summary"]["rejected"] == 1
    assert data["removed"] == {"overview": 1, "old": 0}


@pytest.mark.parametrize("path", ["books/9", "books/3", "books/3/export", "audits/1", "audits/9"])
def test_missing_or_other_kind_is_404(client, path):
    assert client.get(f"/api/knowledge/{path}").status_code == 404


def test_export_is_a_zip_of_markdown(client):
    response = client.get("/api/knowledge/books/1/export")
    assert response.headers["content-disposition"] == 'attachment; filename="widgets-wiki.zip"'
    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert "index.md" in names
    assert all(n.endswith(".md") and "/" not in n for n in names)


def test_audit_coverage_counts_pending_and_failed_apart(client):
    (listed,) = client.get("/api/knowledge/audits").json()
    assert listed["findings"] == {"blocker": 1}
    coverage = client.get("/api/knowledge/audits/3").json()["coverage"]
    assert coverage == listed["coverage"]
    assert coverage["units"] == {"covered": 1, "pending": 1, "failed": 1}
    assert coverage["lines"] == {"covered": 100, "pending": 10, "failed": 40}
    assert coverage["skipped_files"] == 2


@pytest.mark.parametrize("kind,route", [("book", "books"), ("audit", "audits")])
def test_start_returns_the_job(client, jobs, kind, route):
    body = {"owner": "group/sub", "repo": "widgets", "ref": "release/1.0", "budget_usd": 3}
    response = client.post(f"/api/knowledge/{route}", json=body)
    assert response.json() == {"job_id": 7}
    assert jobs.calls == [(kind, {**body, "platform": "github", "budget_usd": 3.0})]


def test_refused_start_is_409_with_the_reason(client, jobs):
    body = {"owner": "acme", "repo": "busy", "budget_usd": 1}
    response = client.post("/api/knowledge/books", json=body)
    assert (response.status_code, response.json()["detail"]) == (409, "A job is already running")


@pytest.mark.parametrize(
    "change",
    [
        {"owner": ".."},
        {"owner": "a//b"},
        {"repo": "a/b"},
        {"repo": ".."},
        {"ref": "--upload-pack=x"},
        {"ref": "a..b"},
        {"budget_usd": 0},
        {"budget_usd": 10_000},
        {"platform": "elsewhere"},
    ],
)
def test_start_rejects_bad_input(client, jobs, change):
    body = {"owner": "acme", "repo": "widgets", "budget_usd": 1, **change}
    assert client.post("/api/knowledge/books", json=body).status_code == 422
    assert jobs.calls == []


def test_only_an_admin_may_start(client, jobs):
    api._app_db.create_user("viewer", "password-123", is_admin=False)
    client.cookies.clear()
    login = client.post("/api/auth/login", json={"username": "viewer", "password": "password-123"})
    assert login.status_code == 200
    body = {"owner": "acme", "repo": "widgets", "budget_usd": 1}
    assert client.post("/api/knowledge/audits", json=body).status_code == 403
    assert jobs.calls == []


def test_the_code_map_is_null_before_the_first_run_and_checks_names(client):
    where = {"owner": "acme", "repo": "widgets"}
    assert client.get("/api/knowledge/code", params=where).json() is None
    assert client.get("/api/knowledge/code", params={**where, "repo": "../x"}).status_code == 422
    assert client.post("/api/knowledge/code", json=where).status_code == 409
    client.cookies.clear()
    assert client.post("/api/knowledge/code", json=where).status_code == 401
