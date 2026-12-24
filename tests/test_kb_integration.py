"""The facts index inside the product: review pointers, long jobs and the agent interface."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from mira.claude_code.errors import claude_error
from mira.config import MiraConfig
from mira.core.diff_parser import parse_diff
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.kb import audit as audit_module
from mira.kb import build as build_module
from mira.kb import jobs
from mira.kb.facts import FactStore
from mira.kb.impact import changed_symbols, impact
from mira.kb.jobs import StartRefused, facts_path, start
from mira.kb.store import KnowledgeStore
from mira.kb.types import AuditReport, AuditUnit, Book, Page, Section, Statement
from mira.platforms import review_jobs

FILES = {
    "app/price.py": "def total(items):\n    return sum(items)\n\n\ndef other():\n    return 1\n",
    "app/shop.py": "from app.price import total\n\n\ndef checkout(cart):\n    return total(cart)\n",
    "tests/test_price.py": "from app.price import total\n\n\ndef test_total():\n    assert total([1]) == 1\n",
}
DIFF = (
    "--- a/app/price.py\n+++ b/app/price.py\n@@ -1,2 +1,2 @@\n def total(items):\n"
    "-    return sum(items)\n+    return sum(items) or None\n"
)


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    for path, text in FILES.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8", newline="\n")
    return root


@pytest.fixture
def snapshot(tree, tmp_path):
    store = FactStore(tmp_path / "facts.db")
    store.index_tree(tree, "c1")
    yield store.snapshot("c1")
    store.close()


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "idx"))
    monkeypatch.setenv("MIRA_CLAUDE_ACCOUNT", "dev")
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="x")
    db.register_repo("acme", "app", 7)
    monkeypatch.setattr(api, "_app_db", db)
    return db


def test_a_change_points_at_its_callers_and_tests(snapshot):
    files = parse_diff(DIFF).files
    assert [s.qualname for s in changed_symbols(snapshot, files)] == ["total"]
    text = impact(snapshot, files)
    assert "app/shop.py:5 in checkout" in text and "tests/test_price.py" in text
    assert "other" not in text
    assert len(impact(snapshot, files, max_chars=60)) < 90


def test_the_cache_starts_over_instead_of_growing(tree, tmp_path, monkeypatch):
    monkeypatch.setattr("mira.kb.facts.MAX_COMMITS", 2)
    store = FactStore(tmp_path / "small.db")
    for commit in ("a", "b", "c"):
        store.index_tree(tree, commit)
    assert store.latest().commit == "c" and store.snapshot("c").symbols(name="total")
    with pytest.raises(KeyError):
        store.snapshot("a")
    store.close()


def test_impact_context_can_be_turned_off_by_config():
    assert MiraConfig().review.impact_context is True


@pytest.fixture
def world(db, tree, monkeypatch):
    @asynccontextmanager
    async def fake_checkout(*_args, **_kwargs):
        yield SimpleNamespace(id="x", path=tree, notes=[])

    async def commit(_job, _provider, ref):
        return ref or "main", "c" * 40

    monkeypatch.setattr(jobs, "checkout", fake_checkout)
    monkeypatch.setattr(jobs, "_commit", commit)
    monkeypatch.setitem(review_jobs._provider_factories, "github", lambda *_: object())
    return db


def begin(kind="book", repo="app", **values):
    return start(kind, platform="github", owner="acme", repo=repo, budget_usd=5.0, **values)


async def test_a_book_job_stores_its_result_beside_the_review_queue(world, monkeypatch):
    seen = {}

    async def build(snapshot, _checkout, _claude, _store, **kwargs):
        seen.update(kwargs, symbols=len(snapshot.symbols()))
        kwargs["on_progress"](2, 3, "overview", "ok")
        return Book(owner="acme", repo="app", commit=snapshot.commit, cost_usd=1.5)

    monkeypatch.setattr(build_module, "build_book", build)
    job_id = begin(ref="dev")
    assert await review_jobs.resume_once("bot") == 0, "the review queue never takes a long job"
    assert await jobs.run_due() is True and await jobs.run_due() is False

    job = world.get_review_job(job_id)
    assert (job.state, job.head_sha, job.cost_usd) == ("completed", "c" * 40, 1.5)
    assert seen["ref"] == "dev" and seen["budget_usd"] == 5.0 and seen["symbols"] >= 4
    row = KnowledgeStore(world).latest("book", "github", "acme", "app")
    assert row["commit"] == "c" * 40
    report = world.get_review_report(job_id)
    assert report["knowledge_id"] == row["id"]
    assert report["progress"] == {"done": 2, "total": 3}


async def test_a_limit_pauses_and_the_job_stays_on_its_commit(world, monkeypatch):
    commits = []

    async def limited(snapshot, *_args, **_kwargs):
        commits.append(snapshot.commit)
        if len(commits) == 1:
            raise claude_error("claude_usage_limit", resets_at=1.0, message="limit")
        return AuditReport(
            owner="acme",
            repo="app",
            units=[AuditUnit(module="app", paths=["app/price.py"], risk=1.0)],
        )

    monkeypatch.setattr(audit_module, "run_audit", limited)
    job_id = begin("audit")
    await jobs.run_due()
    assert world.get_review_job(job_id).state == "paused"

    async def moved(*_args):
        raise AssertionError("a resumed job must not look up a newer commit")

    monkeypatch.setattr(jobs, "_commit", moved)
    world.update_review_job(job_id, resume_at=1.0)
    await jobs.run_due()
    job = world.get_review_job(job_id)
    assert job.state == "incomplete" and "1 of 1 units" in job.reason
    assert commits == ["c" * 40] * 2


async def test_a_crash_is_a_failed_job(world, monkeypatch):
    async def broken(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(build_module, "build_book", broken)
    job_id = begin()
    await jobs.run_due()
    assert world.get_review_job(job_id).state == "failed"


def test_start_is_refused_with_a_reason(world, monkeypatch):
    with pytest.raises(StartRefused):
        begin(repo="unknown")
    begin()
    with pytest.raises(StartRefused):
        begin()
    begin("audit")
    monkeypatch.delenv("MIRA_CLAUDE_ACCOUNT")
    with pytest.raises(StartRefused):
        begin()


async def test_the_agent_interface(db, tree):
    pytest.importorskip("mcp")
    from mira.mcp_server import create_server

    server = create_server(db)

    async def call(tool, /, **arguments):
        return str(await server.call_tool(tool, arguments))

    names = {t.name for t in await server.list_tools()}
    assert names == {
        "pr_status",
        "close_finding",
        "file_context",
        "open_findings",
        "request_review",
        "wiki",
        "search_code",
        "used_by",
    }
    assert "No review of this pull request" in await call("pr_status", repo="acme/app", number=4)
    assert "No wiki" in await call("wiki", repo="acme/app")

    store = FactStore(facts_path("github", "acme", "app"))
    store.index_tree(tree, "c1")
    store.close()
    assert "app/price.py:1" in await call("search_code", repo="acme/app", query="total")
    assert "app/shop.py:5" in await call("used_by", repo="acme/app", name="total")

    text = Statement(text="Prices are summed.")
    page = Page(
        slug="pricing", title="Pricing", sections=[Section(heading="How", statements=[text])]
    )
    KnowledgeStore(db).save(
        "book", "github", "acme", "app", "c1", Book(owner="acme", repo="app", pages=[page])
    )
    assert "pricing: Pricing" in await call("wiki", repo="acme/app")
    assert "Prices are summed" in await call("wiki", repo="acme/app", page="pricing")
