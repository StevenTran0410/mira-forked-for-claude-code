"""How the parts use each other: reviews, audits, wiki, ledger and the agent interface."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from mira.config import ClaudeConfig
from mira.core.claude_reviewer import ClaudeReviewer
from mira.core.diff_parser import parse_diff
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.evaluation import finding_id
from mira.kb import dossier, jobs
from mira.kb.batches import related_batches, without_tests
from mira.kb.facts import FactStore
from mira.kb.for_review import ForReview
from mira.kb.impact import impact
from mira.kb.jobs import facts_path
from mira.kb.store import KnowledgeStore
from mira.kb.types import AuditFinding, AuditReport, Book, Evidence, Page, Section, Statement
from mira.ledger import Ledger
from mira.models import PRInfo
from mira.platforms import review_jobs

WHERE = ("github", "acme", "app")
FILES = {
    "app/price.py": "def total(items):\n    return sum(items)\n\n\ndef other():\n    return 1\n",
    "app/shop.py": "from app.price import total\n\n\ndef checkout(cart):\n    return total(cart)\n",
}
SUM = "    return sum(items)"


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "idx"))
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="x")
    db.register_repo("acme", "app", 7)
    monkeypatch.setattr(api, "_app_db", db)
    return db


@pytest.fixture
def index(tmp_path, db):
    """``index(commit, files)`` stores a commit of the branch and returns its snapshot."""
    path = facts_path(*WHERE)
    path.parent.mkdir(parents=True)
    store = FactStore(path)

    def add(commit="c1", files=FILES, ref="main"):
        root = tmp_path / commit
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8", newline="\n")
        store.index_tree(root, commit, ref)
        return store.snapshot(commit)

    yield add
    store.close()


@pytest.fixture
def ledger(db):
    return Ledger(db, *WHERE)


def finding(title="Sum fails for None", code=SUM, path="app/price.py", line=2):
    return {
        "id": finding_id(path, title, code),
        "path": path,
        "line": line,
        "severity": "warning",
        "title": title,
        "body": "Body.",
        "existing_code": code,
        "verification": "confirmed",
    }


def book(*statements, commit="c1", covers=()):
    page = Page(
        slug="pricing",
        title="Pricing",
        purpose="How prices are made",
        covers=list(covers),
        sections=[Section(heading="How", statements=list(statements))],
    )
    return Book(owner="acme", repo="app", commit=commit, pages=[page])


def said(text="Prices are summed.", quote="return sum(items)", status="supported"):
    where = Evidence(path="app/price.py", start=2, end=2, quote=quote)
    return Statement(text=text, status=status, evidence=[where])


def diff_of(old, new, path="app/price.py", start=1):
    body = "".join(f"-{x}\n" for x in old) + "".join(f"+{x}\n" for x in new)
    head = f"--- a/{path}\n+++ b/{path}\n@@ -{start},{len(old)} +{start},{len(new)} @@\n"
    return parse_diff(head + body).files


def pr(number=5, sha="h" * 40):
    return PRInfo("T", "", "main", "x", "u", number, "acme", "app", head_sha=sha)


# ── Batches and impact ───────────────────────────────────────────────────


def test_batches_lose_nothing_and_keep_related_files_together(index):
    snapshot = index()
    files = []
    for path, lines in (("app/price.py", 60), ("zz/far.py", 60), ("app/shop.py", 60)):
        files += diff_of([], [f"value_{i} = {i}" for i in range(lines)], path)
    size = sum(len(h.content) for h in files[0].hunks)
    batches = related_batches(files, snapshot, max_chars=int(size * 2.5))
    assert [{f.path for f in b.files} for b in batches] == [
        {"app/price.py", "app/shop.py"},
        {"zz/far.py"},
    ] or [{f.path for f in b.files} for b in batches] == [
        {"zz/far.py"},
        {"app/price.py", "app/shop.py"},
    ]
    # A file larger than the limit is reviewed whole.
    alone = related_batches(files, None, max_chars=10)
    assert sorted(f.path for b in alone for f in b.files) == sorted(f.path for f in files)
    assert all(h.content for b in alone for f in b.files for h in f.hunks)


def test_tests_are_set_aside_unless_the_change_is_only_tests():
    paths = ("tests/test_price.py", "tests/data/sample.json", "app/price.py", "notes.md")
    changed = [f for path in paths for f in diff_of([], ["x = 1"], path)]
    code, tests = without_tests(changed)
    assert [f.path for f in code] == ["app/price.py", "notes.md"]
    assert tests == ["tests/test_price.py", "tests/data/sample.json"]
    assert without_tests(changed[:2]) == (changed[:2], [])


def test_the_code_around_a_change_is_handed_over(index, db):
    files = {
        **FILES,
        "app/price.py": "def total(items):\n    first = tax(items)\n    return first\n\n\n"
        "def tax(items):\n    return sum(items)\n\n\ndef unrelated():\n    return 1\n",
    }
    ready = ForReview(db, pr(), index(files=files))
    change = diff_of(["    first = 0"], ["    first = tax(items)"])
    [hunk] = change[0].hunks
    hunk.target_start, hunk.target_length = 2, 1
    assert ready.functions(change) == ["app/price.py:1 total"]
    text = ready.code(change)
    assert "3|     return first" in text and "checkout calls total" in text
    assert "7|     return sum(items)" in text and "unrelated" not in text
    # Moved code is found by its quote, and a place named in the text is shown too.
    claim = ("app/price.py", 1, "return sum(items)", "Wrong for None, see app/shop.py:5.")
    text = ready.evidence([claim])
    assert "7|     return sum(items)" in text and "5|     return total(cart)" in text
    assert ForReview(db, pr(), None).evidence([claim]) == ""


def test_a_removed_name_that_is_still_used_is_pointed_out(index):
    after = {**FILES, "app/price.py": "def amount(items):\n    return sum(items)\n"}
    text = impact(index(files=after), diff_of(["def total(items):"], ["def amount(items):"]))
    assert "`total` was removed from app/price.py" in text and "app/shop.py:5" in text


# ── What a reviewer is told ──────────────────────────────────────────────


def test_a_review_reads_checked_statements_findings_and_decisions(db, index, ledger):
    snapshot = index()
    kept, invented = said(), said("Prices are cached.", status="unchecked")
    KnowledgeStore(db).save("book", *WHERE, "c1", book(kept, invented))
    ledger.record([finding()], source="audit", sha="c1")
    other = finding("Constant is odd", "    return 1", line=6)
    ledger.record([other], source="audit", sha="c1")
    ledger.close(other["id"], "wrong", "by design")

    text = dossier.collect(db, *WHERE, snapshot, ["app/price.py"]).text()
    assert "Prices are summed. (app/price.py:2)" in text and "cached" not in text
    assert "Sum fails for None" in text and "by design" in text
    assert dossier.collect(db, *WHERE, snapshot, ["app/shop.py"]).text() == ""


def test_a_change_that_breaks_a_statement_reports_it(db, index):
    KnowledgeStore(db).save("book", *WHERE, "c1", book(said()))
    head = index("h1", {**FILES, "app/price.py": "def total(items):\n    return 0\n"}, ref="")
    known = ForReview(db, pr(), head)
    [entry] = known.outdated(diff_of([SUM], ["    return 0"], start=2))
    assert (entry["slug"], entry["text"]) == ("pricing", "Prices are summed.")


def test_an_imported_report_is_never_quoted_as_checked(db, index):
    old = book(said())
    old.origin = "imported"
    KnowledgeStore(db).save("book", *WHERE, "c1", old)
    assert dossier.collect(db, *WHERE, index(), ["app/price.py"]).text() == ""


def test_known_findings_are_those_of_this_version_of_the_code(db, index, ledger):
    """ "Already known" silences the reviewer, so it must not hide the change's own defect."""
    ledger.record([finding()], source="pr", sha="x", pr=1)
    without = index("h1", {**FILES, "app/price.py": "def total(items):\n    return 0\n"})
    assert dossier.collect(db, *WHERE, without, ["app/price.py"]).open == []

    snapshot = index("h2")
    assert dossier.collect(db, *WHERE, snapshot, ["app/price.py"]).open
    adds_it = ForReview(db, pr(5), snapshot)
    assert adds_it._collect(diff_of([], ["def total(items):", SUM])).open == []
    assert adds_it._collect(diff_of(["x"], ["def other():"], start=5)).open
    its_own = ForReview(db, pr(1), snapshot)
    assert its_own._collect(diff_of([], ["def total(items):", SUM])).open


def test_only_findings_this_head_could_repair_are_rechecked(db, index, ledger):
    ledger.record([finding()], source="pr", sha="x", pr=1)
    landed = finding("Constant is odd", "    return 1", line=6)
    ledger.record([landed], source="audit", sha="c1")
    files = diff_of([SUM], ["    return 0"], start=2)
    titles = [f["title"] for f in ForReview(db, pr(2), None).to_recheck(files)]
    assert titles == ["Constant is odd"], "code of another open change is only missing here"
    ledger.mark_fixed(landed["id"], "h", "gone", pr=2)
    assert ForReview(db, pr(2), None).to_recheck(files) == []


def test_a_finding_somebody_turned_down_does_not_return(db, ledger):
    ledger.record([finding()], source="pr", sha="x", pr=1)
    ledger.close(finding()["id"], "wrong", "never None")
    again = SimpleNamespace(
        path="app/price.py", title="Sum of None fails", existing_code=SUM.strip()
    )
    assert "never None" in ForReview(db, pr(2), None).turned_down(again)
    again.title = "Reads the whole table into memory"
    assert ForReview(db, pr(2), None).turned_down(again) == ""


# ── Following the branch ─────────────────────────────────────────────────


def test_the_wiki_is_compared_with_the_newest_commit_of_the_branch(db, index):
    index("c1")
    written = book(said(), covers=["app/price.py", "app/shop.py"])
    written.pages[0].modules = [m.name for m in index("c1").modules()]
    assert dossier.current(1, written)[1] == "c1"

    index("c2", {**FILES, "app/tax.py": "RATE = 2\n"})
    now, head = dossier.current(1, written)
    assert (head, now.pages[0].state) == ("c2", "stale") and "app/tax.py" in now.pages[0].note

    changed = index("c3", {**FILES, "app/price.py": "def total(items):\n    return 0\n"})
    now, head = dossier.current(1, written)
    assert head == changed.commit
    assert now.pages[0].sections[0].statements[0].status == "stale"
    # Computed when read: the stored text is untouched, so a revert makes it fresh again.
    assert written.pages[0].state == "ok"


@pytest.fixture
def remote(db, tmp_path, monkeypatch):
    """``remote.files`` is the branch at ``remote.commit``."""
    state = SimpleNamespace(files=FILES, commit="c1", downloads=0)

    @asynccontextmanager
    async def fake_checkout(*_args, **_kwargs):
        state.downloads += 1
        root = tmp_path / f"co-{state.commit}"
        for name, text in state.files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8", newline="\n")
        yield SimpleNamespace(id="x", path=root, notes=[])

    async def commit(_job, _provider, ref):
        return ref or "main", state.commit

    monkeypatch.setattr(jobs, "checkout", fake_checkout)
    monkeypatch.setattr(jobs, "_commit", commit)
    monkeypatch.setitem(review_jobs._provider_factories, "github", lambda *_: object())
    return state


async def test_sync_follows_the_branch_and_the_pull_requests_without_a_model(
    db, remote, ledger, monkeypatch
):
    async def no_model(*_args):
        raise AssertionError("following a branch must not ask a model")

    monkeypatch.setattr(ClaudeReviewer, "_ask", no_model)
    written = book(said())
    written.ref = "main"
    KnowledgeStore(db).save("book", *WHERE, "c1", written)
    ledger.record([finding()], source="pr", sha="x", pr=1)
    db.upsert_pull_request("acme", "app", 1, state="closed")

    await jobs.sync_all()
    await jobs.sync_all()
    assert remote.downloads == 1, "an unchanged branch costs no download"
    assert dossier.current(1, written)[0].pages[0].state == "ok"
    assert ledger.all()[0]["state"] == "withdrawn"

    remote.commit, remote.files = "c2", {**FILES, "app/price.py": "x = 1\n"}
    await jobs.sync_all()
    assert dossier.current(1, written)[0].pages[0].state == "stale"


async def test_an_audit_fills_the_ledger_and_rechecks_only_changed_code(
    db, index, ledger, monkeypatch, tmp_path
):
    asked = []

    async def ask(_self, _model, _system, prompt, _schema, _checkout, _step):
        asked.append(prompt)
        return {"answers": [{"index": 0, "state": "fixed", "reason": "It returns 0 now."}]}

    monkeypatch.setattr(ClaudeReviewer, "_ask", ask)
    still = finding("Constant is odd", "    return 1", line=6)
    ledger.record([finding(), still], source="audit", sha="c0")
    # Only in an open pull request: its code is missing here, which repairs nothing.
    waiting = finding("Tax is lost", "    tax = 0", "app/tax.py", 1)
    ledger.record([waiting], source="pr", sha="x", pr=9)

    files = {
        **FILES,
        "app/price.py": "def total(items):\n    return 0\n\n\ndef other():\n    return 1\n",
    }
    snapshot = index("c1", files)
    new = AuditFinding(
        fingerprint=finding_id("app/shop.py", "No cart", "return total(cart)"),
        path="app/shop.py",
        line=5,
        severity="warning",
        title="No cart",
        body="Body.",
        quote="return total(cart)",
        verdict="confirmed",
    )
    wrong = new.model_copy(update={"title": "Nonsense", "verdict": "rejected"})
    report = AuditReport(owner="acme", repo="app", commit="c1", findings=[new, wrong])
    tree = SimpleNamespace(id="x", path=tmp_path / "c1", notes=[])
    await jobs._settle(ledger, report, snapshot, tree, ClaudeConfig(checkout_dir=str(tmp_path)))

    assert len(asked) == 1 and "Sum fails" in asked[0]
    assert "Constant is odd" not in asked[0] and "Tax is lost" not in asked[0]
    assert {r["title"]: r["state"] for r in ledger.all()} == {
        "Sum fails for None": "fixed",
        "Constant is odd": "open",
        "Tax is lost": "open",
        "No cart": "open",
    }


# ── Coding agents ────────────────────────────────────────────────────────


async def test_an_agent_gets_everything_known_about_a_file_in_one_call(db, index, ledger):
    pytest.importorskip("mcp")
    from mira.mcp_server import create_server

    server = create_server(db)

    async def call(tool, /, **arguments):
        return str(await server.call_tool(tool, {"repo": "acme/app", **arguments}))

    assert "No open findings" in await call("open_findings")
    index()
    KnowledgeStore(db).save("book", *WHERE, "c1", book(said()))
    ledger.record([finding()], source="audit", sha="c1")
    text = await call("file_context", paths=["app/price.py"])
    for part in ("app/shop.py:5", "Prices are summed", "Sum fails for None", "Pricing"):
        assert part in text

    ledger.mark_fixed(finding()["id"], "h", "guard", pr=4)
    assert "repaired in #4, not merged" in await call("open_findings")
    index("c2", {**FILES, "app/price.py": "x = 1\n"})
    contents = await call("wiki")
    assert "(stale)" in contents and "compared with c2" in contents


async def test_the_code_map_shows_what_the_static_index_knows(db, remote):
    assert jobs.code_map(*WHERE) is None
    assert await jobs.index_code(*WHERE) is True
    assert await jobs.index_code(*WHERE) is False, "an unchanged branch is not read again"
    seen = jobs.code_map(*WHERE)
    assert (seen["files"], seen["functions"], seen["imports"]) == (2, 3, 1)
    assert [m["files"] for m in seen["modules"]] == [2] and seen["unread"] == []
    with pytest.raises(jobs.StartRefused):
        await jobs.index_code("github", "acme", "unknown")
