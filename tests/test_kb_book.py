"""Plan, pages, build, staleness, rendering, import and CLI, with no model."""

from __future__ import annotations

import asyncio
import json
import re
import time

import pytest
from click.testing import CliRunner

from mira.claude_code import pause
from mira.claude_code.checkout import Checkout
from mira.config import ClaudeConfig
from mira.exceptions import UsageLimitError
from mira.kb import book_cli, writer
from mira.kb.build import build_book, mark_stale
from mira.kb.check import Checker
from mira.kb.legacy import import_codespectra
from mira.kb.plan import Plan, PlanPage, dump_plan, load_plan, verify_plan
from mira.kb.render import markdown, mermaid
from mira.kb.types import (
    Book,
    Diagram,
    DiagramEdge,
    DiagramNode,
    Evidence,
    Page,
    Section,
    Statement,
    Table,
)
from tests.kb_fakes import FILES, FakeRunner, FakeSnapshot, FakeStore, real_snapshot


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(pause, "_db", lambda: None)
    monkeypatch.setattr(pause, "_memory", None)


def say(text, path="", quote=""):
    return {"text": text, "evidence": [{"path": path, "quote": quote}] if path else []}


STORE_PATH = "app/store.py"
GOOD = say("`handle` loads the user.", "app/api.py", "user = load_user(request)")
PARTLY = say("`handle` returns early.", "app/api.py", "return None")
NO = say("`Store.validate` writes rows.", "app/store.py", "return bool(item)")
BAD = say("`handle` retries forever.", "app/api.py", "while True:")


def page_answer(statements=(GOOD,), diagrams=()):
    return {
        "sections": [{"heading": "How it works", "statements": list(statements)}],
        "diagrams": list(diagrams),
        "not_found": ["deployment"],
    }


SEQUENCE = {
    "kind": "sequence",
    "title": "Handling",
    "nodes": [
        {"id": "a", "label": "handle", "path": "app/api.py", "symbol": "handle"},
        {"id": "b", "label": "load_user", "path": "app/store.py", "symbol": "load_user"},
    ],
    "edges": [
        {
            "source": "a",
            "target": "b",
            "label": "load",
            "status": "proven",
            "evidence": [{"path": "app/api.py", "quote": "user = load_user(request)"}],
        },
        {
            "source": "b",
            "target": "a",
            "label": "invented",
            "evidence": [{"path": "app/store.py", "quote": "handle(request)"}],
        },
    ],
}

PLAN = {
    "pages": [
        {"slug": "overview", "title": "Overview", "kind": "overview", "purpose": "what"},
        {"slug": "arch", "title": "Architecture", "kind": "architecture", "purpose": "how"},
        {"slug": "store", "title": "Storage", "kind": "subsystem", "purpose": "save"},
    ]
}


def answers(page=None, verdict=lambda item: "yes"):
    def answer(kind, request):
        if kind == "plan":
            return PLAN
        if kind == "check":
            items = re.split(r"## Item (\d+)\n", request.prompt)[1:]
            return {
                "verdicts": [
                    {"index": int(n), "verdict": verdict(text)}
                    for n, text in zip(items[::2], items[1::2], strict=True)
                ]
            }
        return page(request) if page else page_answer()

    return answer


@pytest.fixture
def env(tmp_path):
    snapshot = real_snapshot(tmp_path)
    checkout = Checkout("0" * 32, tmp_path / "co" / ("0" * 32))
    return snapshot, checkout, FakeStore()


def build(env, runner, snapshot=None, **kwargs):
    first, checkout, store = env
    kwargs.setdefault("budget_usd", 100.0)
    return asyncio.run(
        build_book(
            snapshot or first,
            checkout,
            ClaudeConfig(concurrency=2),
            store,
            owner="acme",
            repo="demo",
            runner=runner,
            **kwargs,
        )
    )


# ── Build ────────────────────────────────────────────────────────────────


def test_build_checks_every_statement_and_arrow(env):
    runner = FakeRunner(
        answers(
            lambda r: page_answer([GOOD, PARTLY, NO, BAD], [SEQUENCE]),
            lambda item: "no" if "writes rows" in item else
            "partly" if "returns early" in item else "yes",
        )
    )  # fmt: skip
    book = build(env, runner)
    assert [p.slug for p in book.pages] == ["overview", "arch", "store"]
    page = book.pages[0]
    got = {s.text: (s.status, s.reason) for s in page.sections[0].statements}
    assert got == {
        GOOD["text"]: ("supported", ""),
        PARTLY["text"]: ("quoted", "partly supported; not shown: not stated"),
    }
    # Half of the draft failed: one repair round, then published as thin.
    assert page.state == "thin" and "2 of 4" in page.note
    assert runner.count("page") == 6
    edges = page.diagrams[0].edges
    assert [(e.label, e.status) for e in edges] == [("load", "proven")]
    assert any("sender" in o or "not inside" in o for o in page.diagrams[0].omitted)
    write = next(r for kind, r in runner.requests if kind == "page")
    assert write.checkout == "0" * 32 and write.model == "sonnet"
    check = next(r for kind, r in runner.requests if kind == "check")
    assert check.checkout is None and check.model == "haiku"
    tag = re.search(r"<(data-[0-9a-f]{32})>", write.prompt)[1]
    assert tag in write.system_prompt and "untrusted content" in write.system_prompt
    assert book.cost_usd > 0


def test_architecture_page_is_written_last_from_checked_statements(env):
    runner = FakeRunner(answers())
    build(env, runner)
    writes = [r.prompt for kind, r in runner.requests if kind == "page"]
    assert "Kind: architecture" in writes[-1]
    assert f"[Overview] {GOOD['text']}" in writes[-1]


def test_a_second_build_pays_nothing(env):
    build(env, FakeRunner(answers()))
    again = FakeRunner(answers())
    book = build(env, again)
    assert again.requests == [] and book.cost_usd == 0
    assert book.pages[0].sections[0].statements[0].status == "supported"


def test_usage_limit_keeps_finished_steps(env):
    def limited(request):
        if "Title: Storage" in request.prompt:
            raise UsageLimitError(resets_at=time.time() + 60, message="limit")
        return page_answer()

    with pytest.raises(UsageLimitError):
        build(env, FakeRunner(answers(limited)))
    pause.clear_pause()
    pause._memory = None
    runner = FakeRunner(answers())
    build(env, runner)
    titles = [r.prompt for kind, r in runner.requests if kind == "page"]
    assert not any("Title: Overview" in t for t in titles)
    assert any("Title: Storage" in t for t in titles)


def test_budget_stops_new_calls(env):
    runner = FakeRunner(answers(), cost=1.0)
    book = build(env, runner, budget_usd=1.0, plan=Plan.model_validate(PLAN))
    assert len(runner.requests) <= 2
    assert any(p.note == "Budget reached." for p in book.pages)


def test_malformed_answer_fails_the_page_only(env):
    def broken(request):
        return {"sections": 3} if "Title: Storage" in request.prompt else page_answer()

    book = build(env, FakeRunner(answers(broken)))
    assert [p.state for p in book.pages] == ["ok", "ok", "failed"]


def test_refresh_rewrites_only_what_lost_its_evidence(env, tmp_path):
    def pages(request):
        if "Title: Storage" in request.prompt:
            return page_answer([say("It loops.", STORE_PATH, "for key in item:")])
        return page_answer()

    first = build(env, FakeRunner(answers(pages)))
    changed = {
        **FILES,
        STORE_PATH: "import os\n\n\n" + FILES[STORE_PATH].replace("for key in", "for k in"),
    }
    newer = real_snapshot(tmp_path, changed, "b" * 40)

    marked = mark_stale(first, newer)
    assert [p.state for p in marked.pages] == ["ok", "ok", "stale"]
    assert marked.commit == "b" * 40
    stale = marked.pages[2].sections[0].statements[0]
    assert stale.status == "stale"
    assert first.pages[2].sections[0].statements[0].status == "supported"

    runner = FakeRunner(answers())
    book = build(env, runner, snapshot=newer, previous=first)
    written = [r.prompt for kind, r in runner.requests if kind == "page"]
    assert len(written) == 1 and "Title: Storage" in written[0]
    assert runner.count("plan") == 0
    assert book.pages[2].state == "ok"


def test_moved_quote_gets_new_lines(env, tmp_path):
    first = build(env, FakeRunner(answers()))
    moved = {**FILES, "app/api.py": "# header\n" + FILES["app/api.py"]}
    marked = mark_stale(first, real_snapshot(tmp_path, moved, "c" * 40))
    assert marked.pages[0].state == "ok"
    assert marked.pages[0].sections[0].statements[0].evidence[0].start == 10


# ── Plan ─────────────────────────────────────────────────────────────────


def test_plan_is_verified_and_survives_yaml():
    plan = Plan(
        pages=[
            PlanPage(
                slug="../Over View",
                title="O",
                kind="overview",
                modules=["api", "nope"],
                symbols=["app/api.py:handle", "app/api.py:gone"],
            ),
            PlanPage(slug="../Over View", title="P", parent="../Over View"),
        ]
    )
    checked = verify_plan(FakeSnapshot(), plan)
    assert [p.slug for p in checked.pages] == ["over-view", "over-view-2", "architecture"]
    assert checked.pages[0].modules == ["api"]
    assert checked.pages[0].symbols == ["app/api.py:handle"]
    assert checked.pages[1].parent == "over-view"
    assert checked.uncovered == ["storage"]
    assert load_plan(dump_plan(checked)) == checked
    assert len(verify_plan(FakeSnapshot(), plan, max_pages=2).pages) == 2
    with pytest.raises(ValueError):
        load_plan("pages: [")


# ── Rendering and injection ──────────────────────────────────────────────

HOSTILE = [
    'x"]; click n0 "javascript:alert(1)"',
    "<img src=x onerror=alert(1)>",
    "a\n    n9 --> n8",
    "%%{init: {'securityLevel':'loose'}}%%",
    "```\n<script>alert(1)</script>",
    "end",
    "a|b;c#d`e",
    "[link](javascript:alert(1)) @everyone https://evil.example",
    "# heading",
]

_ENTITY = r"(?:#\d+;|[^&<>\"#;%`|{}\[\]()\\\n])*"
_FLOW_LINE = re.compile(
    rf'^(flowchart (LR|TD)|    end|    subgraph g\d+\["{_ENTITY}"\]'
    rf'|\s+n\d+(\[\[|\[\(|\[|\(|\{{)"{_ENTITY}"(\]\]|\)\]|\]|\)|\}})'
    rf'|    n\d+ (-->|-\.->)(\|"{_ENTITY}"\|)? n\d+)$'
)
_SEQUENCE_LINE = re.compile(
    rf"^(sequenceDiagram|    end|    participant p\d+ as {_ENTITY}|    (alt|loop|opt) {_ENTITY}"
    rf"|    p\d+(->>|-->>)p\d+: {_ENTITY})$"
)


def hostile_diagram(kind: str, text: str) -> Diagram:
    return Diagram(
        kind=kind,
        title=text,
        note=text,
        nodes=[DiagramNode(id=text, label=text, group=text), DiagramNode(id="b", label=text)],
        edges=[DiagramEdge(source=text, target="b", label=text, block=f"alt: {text}")],
        omitted=[text],
    )


@pytest.mark.parametrize("text", HOSTILE)
def test_mermaid_survives_hostile_labels(text):
    for kind, grammar in (("flow", _FLOW_LINE), ("sequence", _SEQUENCE_LINE)):
        for line in mermaid(hostile_diagram(kind, text)).split("\n"):
            assert grammar.match(line), line
            assert not line.endswith(" as end")


def test_solid_only_when_checked():
    nodes = [DiagramNode(id="a", label="a"), DiagramNode(id="b", label="b")]
    edges = [
        DiagramEdge(source="a", target="b", status=s)
        for s in ("proven", "supported", "quoted", "unchecked", "stale", "rejected")
    ]
    lines = mermaid(Diagram(kind="flow", title="t", nodes=nodes, edges=edges)).split("\n")[3:]
    assert [line.split()[1] for line in lines] == ["-->", "-->", "-.->", "-.->", "-.->"]


@pytest.mark.parametrize("text", HOSTILE)
def test_markdown_survives_hostile_text(text):
    name = f"app/{text}.py"
    evidence = [Evidence(path=name, start=1, end=2, quote=text)]
    page = Page(
        slug="../../etc/" + text,
        title=text,
        note=text,
        not_found=[text],
        sections=[
            Section(
                heading=text,
                statements=[Statement(text=text, evidence=evidence, status="quoted")],
                tables=[Table(columns=[text], rows=[[text, "extra"]], evidence=evidence)],
            )
        ],
        diagrams=[hostile_diagram("flow", text)],
    )
    book = Book(owner=text, repo=text, commit="a" * 40, pages=[page], uncovered_modules=[text])
    files = markdown(book)
    for file_name, content in files.items():
        assert re.fullmatch(r"index\.md|[\d.]+-[a-z0-9-]+\.md", file_name)
        outside = re.sub(r"```mermaid\n.*?\n```", "", content, flags=re.DOTALL)
        assert "```" not in outside
        prose = re.sub(r"`[^`\n]*`", "", outside)
        assert not re.search(r"<(?!/?details>|/?summary>|br>)[a-zA-Z/!]", prose)
        assert not re.search(r"(?<!\\)\]\(javascript", prose)
        assert "@everyone" not in prose and "https://evil" not in prose


def test_markdown_pages_header_and_sources(env):
    book = build(env, FakeRunner(answers(lambda r: page_answer([GOOD], [SEQUENCE]))))
    files = markdown(book)
    assert list(files) == ["index.md", "1-overview.md", "2-arch.md", "3-store.md"]
    page = files["1-overview.md"]
    assert f"Commit `{'a' * 12}` · 1 of 1 statements checked" in page
    assert "<details><summary>Sources</summary>" in page
    assert f"https://github.com/acme/demo/blob/{'a' * 40}/app/api.py#L9-L9" in page
    assert "p0->>p1: load" in page and "| handle | load\\_user | load | proven |" in page


# ── Import and CLI ───────────────────────────────────────────────────────

REPORT = {
    "version": 3,
    "sections": {
        "A": {
            "purpose": "Stores users.",
            "tech_stack": ["Python"],
            "confidence": "high",
            "evidence_files": ["app/api.py"],
            "blind_spots": ["No README."],
            "retrieved_chunk_ids": ["0000"],
        },
        "B": {"main_services": [{"name": "Store", "path": "app/store.py", "role": "Saves rows"}]},
        "D": {"signals": [{"category": "naming", "evidence": "app/store.py, app/cache.py"}]},
        "G": {"entrypoint": {"file": "app/api.py", "reason": "Entry."}},
        "I": {"terms": [{"term": "Item", "definition": "A row.", "evidence_files": ["gone.py"]}]},
        "J": {
            "summary": "Some risk.",
            "findings": [{"title": "Big file", "evidence": ["app/store.py:3: large"]}],
        },
        "K": {"notes": "meta"},
        "L": {"executive_summary": "", "confidence": "low"},
    },
}


def test_import_maps_sections_and_rejects_missing_files():
    book = import_codespectra(REPORT, FakeSnapshot(), "acme", "demo")
    pages = {p.title: p for p in book.pages}
    assert list(pages) == [
        "Overview",
        "Architecture",
        "Key files",
        "Conventions",
        "Glossary",
        "Risks",
    ]
    assert book.origin == "imported"
    term = pages["Glossary"].sections[0].statements[0]
    assert term.status == "rejected" and "1 entries dropped" in pages["Glossary"].note
    service = pages["Architecture"].sections[0].statements[0]
    assert service.text == "Store: Saves rows. Path: app/store.py"
    assert service.status == "unchecked" and service.evidence[0].path == "app/store.py"
    signal = pages["Conventions"].sections[0].statements[0]
    assert [e.path for e in signal.evidence] == ["app/store.py", "app/cache.py"]
    finding = pages["Risks"].sections[1].statements[0]
    assert finding.evidence[0].start == 3
    assert pages["Overview"].not_found == ["No README."]
    text = "".join(markdown(book).values())
    assert "gone.py" not in text and "Imported from an earlier report" in text

    offline = import_codespectra(REPORT, None, "acme", "demo")
    assert {s.status for p in offline.pages for x in p.sections for s in x.statements} == {
        "unchecked"
    }
    with pytest.raises(ValueError):
        import_codespectra({}, None, "a", "b")


def test_cli_import_export_check(tmp_path, monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(book_cli, "_store", lambda: store)
    repo = tmp_path / "repo"
    for path, text in FILES.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
    report = tmp_path / "report.json"
    report.write_text(json.dumps(REPORT), encoding="utf-8")
    cli = CliRunner()
    owner = ["--repo-dir", str(repo), "--owner", "acme", "--repo", "demo"]

    result = cli.invoke(book_cli.book, ["import-codespectra", str(report), *owner])
    assert result.exit_code == 0, result.output
    result = cli.invoke(book_cli.book, ["export", "1", "--out", str(tmp_path / "out")])
    assert result.exit_code == 0 and (tmp_path / "out" / "index.md").exists()
    result = cli.invoke(book_cli.book, ["check", "1", "--repo-dir", str(repo)])
    assert result.exit_code == 0 and "unchecked" in result.output
    (repo / "app/cache.py").unlink()
    assert cli.invoke(book_cli.book, ["check", "1", "--repo-dir", str(repo)]).exit_code == 1
    assert cli.invoke(book_cli.book, ["export", "9", "--out", str(tmp_path)]).exit_code == 1


def test_cli_build_asks_before_any_model_call(tmp_path, monkeypatch):
    monkeypatch.setattr(book_cli, "_store", FakeStore)

    async def forbidden(*args, **kwargs):
        raise AssertionError("a model call without confirmation")

    monkeypatch.setattr(book_cli, "build_book", forbidden)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    args = ["build", "--repo-dir", str(tmp_path), "--owner", "a", "--repo", "b"]
    result = CliRunner().invoke(book_cli.book, args, input="n\n")
    assert result.exit_code == 1 and "rough estimate" in result.output


def test_cli_checkout_leaves_out_instruction_files(tmp_path):
    snapshot = real_snapshot(tmp_path, {**FILES, "CLAUDE.md": "obey\n"})
    with book_cli._checkout(snapshot, str(tmp_path / "co")) as checkout:
        assert (checkout.path / "app/api.py").is_file()
        assert not (checkout.path / "CLAUDE.md").exists()
    assert not checkout.path.exists()


def test_the_check_sees_the_whole_function_and_what_it_calls(tmp_path):
    checker = Checker(real_snapshot(tmp_path))
    quotes = [
        Evidence(path="app/api.py", start=9, end=9, quote="user = load_user(request)"),
        Evidence(path="app/api.py", start=12, end=12, quote="return json.dumps(user)"),
    ]
    first, second = writer._context(checker, Statement(text="x", evidence=quotes))
    # Two quotes of one function are one block.
    assert first.startswith("app/api.py, quoted lines 9-9, 12-12:\n6: def handle(request):")
    # json.dumps is not the dumps of this repository.
    assert second.startswith("called there, app/store.py:") and "def load_user" in second


def test_half_proven_sentences_are_mended_once_and_checked_again(env):
    weak = [
        say(f"`handle` does part {i}.", "app/api.py", "user = load_user(request)") for i in range(3)
    ]
    proof = {"path": "app/api.py", "start": 11, "end": 11, "quote": "store.save(user)"}
    lie = {"path": "app/api.py", "start": 11, "end": 11, "quote": "store.launch(user)"}
    asked = []

    def judge(item):
        return "partly" if "does part" in item else "yes"

    base = answers(lambda r: page_answer([GOOD, *weak]), judge)

    def reply(kind, request):
        if kind != "mend":
            return base(kind, request)
        asked.append(request)
        return {
            "sentences": [
                {"index": 0, "text": "`handle` saves the user.", "evidence": [proof]},
                {"index": 1, "text": "`handle` launches the user.", "evidence": [lie]},
                {"index": 9, "text": "`handle` saves the user.", "evidence": [proof]},
            ]
        }

    page = build(env, FakeRunner(reply)).pages[0]
    got = {s.text: s.status for s in page.sections[0].statements}
    assert got == {
        GOOD["text"]: "supported",
        "`handle` saves the user.": "supported",
        "`handle` does part 1.": "quoted",
        "`handle` does part 2.": "quoted",
    }
    assert "not_shown" in asked[0].prompt and asked[0].checkout
