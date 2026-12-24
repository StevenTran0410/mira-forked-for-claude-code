"""One page: a read-only Claude run, code checks, a small model check and one repair."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any, Protocol

from pydantic import BaseModel, Field, ValidationError

from mira.claude_code.checkout import Checkout
from mira.claude_code.types import ClaudeRequest
from mira.config import ClaudeConfig
from mira.core.claude_reviewer import _data_block, _new_tag
from mira.exceptions import LLMError, UsageLimitError
from mira.kb import prompts
from mira.kb.check import UNIVERSAL_REASON, Checker
from mira.kb.diagrams import module_map, validate
from mira.kb.plan import PlanPage
from mira.kb.types import (
    Diagram,
    DiagramEdge,
    Evidence,
    Page,
    Section,
    Snapshot,
    Statement,
    Symbol,
)
from mira.llm.claude_cli import ClaudeCLIProvider, claude_model

PROMPT_VERSION = "book-3"
# Short, bounded questions about one sentence each.
CHECK_MODEL = "haiku"
_MAX_REJECTED = 0.25
_MAX_UNSOURCED = 0.2
_MAX_SYMBOLS = 400
_CONTEXT_LINES = 12
_FUNCTION_LINES = 60
_CALLED, _CALLED_LINES = 2, 25
_PARTLY = "partly supported; not shown: "
_MEND_FROM = 3


class BudgetExceededError(Exception):
    pass


class Steps(Protocol):
    def get_step(self, key: str) -> dict[str, Any] | None: ...
    def save_step(self, key: str, output: dict[str, Any], cost_usd: float) -> None: ...


class Calls:
    """Every model call of a book is a stored step, so nothing is paid for twice."""

    def __init__(
        self,
        client: ClaudeCLIProvider,
        claude: ClaudeConfig,
        store: Steps,
        snapshot: Snapshot,
        checkout: Checkout | None,
        budget_usd: float,
    ) -> None:
        self.client = client
        self.claude = claude
        self.store = store
        self.blobs = {f.path: f.blob for f in snapshot.files()}
        self.checkout = checkout
        self.budget_usd = budget_usd

    async def ask(
        self,
        *,
        system: str,
        data: str,
        schema: dict[str, Any],
        model: str,
        task: str,
        inputs: Sequence[str] = (),
        read: bool = False,
    ) -> Any:
        """The structured answer; ``inputs`` are the files whose change makes it outdated."""
        model = claude_model(model)
        blobs = [(p, self.blobs.get(p, "")) for p in sorted(inputs)]
        state = [PROMPT_VERSION, model, system, data, schema, blobs]
        key = "book:" + hashlib.sha256(json.dumps(state).encode()).hexdigest()
        if (step := self.store.get_step(key)) and all(
            self.blobs.get(p) == blob for p, blob in step["cited"].items()
        ):
            return step["answer"]
        if self.client.total_cost_usd >= self.budget_usd:
            raise BudgetExceededError
        tag = _new_tag()
        request = ClaudeRequest(
            prompt=f"{_data_block(tag, data)}\n\n{task}",
            system_prompt=prompts.fill(system, tag, max_turns=self.claude.review_max_turns),
            model=model,
            effort=self.claude.effort,
            json_schema=schema,
            checkout=self.checkout.id if read and self.checkout else None,
            max_turns=self.claude.review_max_turns if read else 6,
            timeout_seconds=self.claude.timeout_seconds,
        )
        result = await self.client.send(request)
        answer = result.structured
        cited = {p: self.blobs[p] for p in _paths(answer) if p in self.blobs}
        self.store.save_step(key, {"answer": answer, "cited": cited}, result.usage.cost_usd)
        return answer


def _paths(value: Any) -> set[str]:
    if isinstance(value, dict):
        own = {value["path"]} if isinstance(value.get("path"), str) else set()
        return own.union(*(_paths(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_paths(v) for v in value))
    return set()


# ── Schemas and prompts ──────────────────────────────────────────────────

_TEXT = {"type": "string"}


def _object(required: list[str], **properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required}


def _array(items: Any) -> dict[str, Any]:
    return {"type": "array", "items": items}


_EVIDENCE = _array(
    _object(
        ["path", "quote"],
        path=_TEXT,
        start={"type": "integer"},
        end={"type": "integer"},
        quote=_TEXT,
    )
)
_DIAGRAM = _object(
    ["kind", "title", "nodes", "edges"],
    kind={"type": "string", "enum": ["sequence", "flow", "architecture"]},
    title=_TEXT,
    nodes=_array(
        _object(
            ["id", "label"],
            id=_TEXT,
            label=_TEXT,
            path=_TEXT,
            symbol=_TEXT,
            shape={"type": "string", "enum": ["box", "round", "decision", "store", "external"]},
        )
    ),
    edges=_array(
        _object(
            ["source", "target", "label", "evidence"],
            source=_TEXT,
            target=_TEXT,
            label=_TEXT,
            block=_TEXT,
            evidence=_EVIDENCE,
        )
    ),
)
PAGE_SCHEMA = _object(
    ["sections"],
    sections=_array(
        _object(
            ["heading", "statements"],
            heading=_TEXT,
            statements=_array(_object(["text", "evidence"], text=_TEXT, evidence=_EVIDENCE)),
            tables=_array(
                _object(
                    ["columns", "rows", "evidence"],
                    columns=_array(_TEXT),
                    rows=_array(_array(_TEXT)),
                    evidence=_EVIDENCE,
                )
            ),
        )
    ),
    diagrams=_array(_DIAGRAM),
    not_found=_array(_TEXT),
)

_CHECK_SCHEMA = _object(
    ["verdicts"],
    verdicts=_array(
        _object(
            ["index", "verdict"],
            index={"type": "integer"},
            verdict={"type": "string", "enum": ["yes", "partly", "no"]},
            missing={"type": "string"},
        )
    ),
)


_MEND_SCHEMA = _object(
    ["sentences"],
    sentences=_array(
        _object(
            ["index", "text", "evidence"],
            index={"type": "integer"},
            text={"type": "string"},
            evidence=_EVIDENCE,
        )
    ),
)


class _Draft(BaseModel):
    sections: list[Section] = Field(default_factory=list)
    diagrams: list[Diagram] = Field(default_factory=list)
    not_found: list[str] = Field(default_factory=list)


class _Checked(BaseModel):
    draft: _Draft
    total: int = 0
    failures: list[str] = Field(default_factory=list)

    @property
    def share(self) -> float:
        return len(self.failures) / self.total if self.total else 1.0


# ── Data blocks ──────────────────────────────────────────────────────────


def _seed(snapshot: Snapshot, page: PlanPage, others: list[PlanPage]) -> tuple[str, list[str]]:
    """What the writer is told, and the files the page is about."""
    paths = [p for m in snapshot.modules() if m.name in page.modules for p in m.paths]
    paths += [s.rsplit(":", 1)[0] for s in page.symbols]
    paths = sorted(dict.fromkeys(paths))
    lines = [
        f"## Page\nTitle: {page.title}\nKind: {page.kind}\nPurpose: {page.purpose}",
        "## Other pages of this documentation\n"
        + "\n".join(f"- {p.title}: {p.purpose}" for p in others if p.slug != page.slug),
    ]
    if page.symbols:
        lines.append("## Start here\n" + "\n".join(f"- {s}" for s in page.symbols))
    symbols = [
        f"- {s.path}:{s.start}-{s.end} {s.kind} {s.qualname}"
        for path in paths
        for s in snapshot.symbols(path)
    ]
    if len(symbols) > _MAX_SYMBOLS:
        symbols = [*symbols[:_MAX_SYMBOLS], f"- … {len(symbols) - _MAX_SYMBOLS} more"]
    lines.append("## Files of this page\n" + "\n".join(f"- {p}" for p in paths))
    lines.append("## Symbols\n" + "\n".join(symbols))
    return "\n\n".join(lines), paths


def _architecture_seed(snapshot: Snapshot, checked: list[Page]) -> str:
    lines = ["## Imports between modules"]
    lines += [f"- {e.source} -> {e.target} ({e.count})" for e in snapshot.module_edges()]
    lines.append("\n## Statements already checked on other pages")
    for page in checked:
        for section in page.sections:
            for s in section.statements:
                if s.status in ("proven", "supported"):
                    at = ", ".join(f"{e.path}:{e.start}" for e in s.evidence)
                    lines.append(f"- [{page.title}] {s.text} ({at})")
    return "\n".join(lines)


# ── Checks ───────────────────────────────────────────────────────────────


def _code_checks(checker: Checker, answer: Any) -> _Checked:
    draft = _Draft.model_validate(answer)
    total = 0
    failures: list[str] = []
    sections = []
    unsourced: list[Statement] = []
    for section in draft.sections:
        kept = []
        for statement in section.statements:
            total += 1
            result = checker.statement(statement)
            if result.status == "rejected":
                failures.append(f"{statement.text} -- {result.reason}")
            else:
                kept.append(result)
                if result.status == "unchecked":
                    unsourced.append(result)
        tables = []
        for table in section.tables:
            total += 1
            located = [checker.locate(e) for e in table.evidence if e.quote]
            found = [e for e in located if e]
            cells = " ".join(c for row in table.rows for c in row)
            if (
                found
                and len(found) == len(located)
                and not checker.unknown_identifiers(cells, found)
            ):
                tables.append(table.model_copy(update={"evidence": found}))
            else:
                failures.append(f"table in {section.heading} -- evidence or names not found")
        sections.append(Section(heading=section.heading, statements=kept, tables=tables))
    # Text without a source is for orientation, not for the substance of a page.
    excess = unsourced[int(total * _MAX_UNSOURCED) or 1 :]
    for section in sections:
        section.statements = [s for s in section.statements if s not in excess]
    failures += [f"{s.text} -- too many sentences without a source" for s in excess]
    diagrams = [
        validate(checker, d.model_copy(update={"omitted": [], "note": ""}))
        for d in draft.diagrams
        if d.kind != "module_map"
    ]
    draft = _Draft(
        sections=[s for s in sections if s.statements or s.tables],
        diagrams=[d for d in diagrams if d.edges],
        not_found=draft.not_found,
    )
    return _Checked(draft=draft, total=total, failures=failures)


def _window(snapshot: Snapshot, e: Evidence) -> tuple[int, int]:
    """The whole function around a quote, or some lines when it is long or there is none."""
    symbol = snapshot.enclosing(e.path, e.start)
    if symbol and symbol.kind != "class" and symbol.end - symbol.start < _FUNCTION_LINES:
        return symbol.start, max(symbol.end, e.end)
    return max(e.start - _CONTEXT_LINES, 1), e.end + _CONTEXT_LINES


def _called(snapshot: Snapshot, e: Evidence) -> list[Symbol]:
    """Functions the quoted lines call, where the index is sure which one it is."""
    sites = [s for s in snapshot.calls(e.path) if e.start <= s.line <= e.end]
    return [
        symbol
        for site in sites
        for symbol in snapshot.symbols(name=site.name)
        if any(c.site == site and c.level == "exact" for c in snapshot.callers(symbol))
    ]


def _context(checker: Checker, item: Statement | DiagramEdge) -> list[str]:
    def code(path: str, first: int, last: int) -> str:
        lines = checker.lines(path, first, last)
        return "\n".join(f"{n}: {line[:300]}" for n, line in enumerate(lines, first))

    quotes: dict[tuple[str, int, int], list[str]] = {}
    called: dict[tuple[str, str], Symbol] = {}
    for e in item.evidence:
        if e.quote:
            place = (e.path, *_window(checker.snapshot, e))
            quotes.setdefault(place, []).append(f"{e.start}-{e.end}")
            called |= {(s.path, s.qualname): s for s in _called(checker.snapshot, e)}
    blocks = [
        f"{path}, quoted lines {', '.join(lines)}:\n{code(path, first, last)}"
        for (path, first, last), lines in quotes.items()
    ]
    for symbol in list(called.values())[:_CALLED]:
        if any(symbol.path == p and first <= symbol.start <= last for p, first, last in quotes):
            continue
        last = min(symbol.end, symbol.start + _CALLED_LINES)
        blocks.append(
            f"called there, {symbol.path}:\n{code(symbol.path, symbol.start, last)}"
            + ("\n(goes on)" if last < symbol.end else "")
        )
    return blocks


async def _ask_check(
    calls: Calls, checker: Checker, items: list[tuple[str, Statement | DiagramEdge]]
) -> dict[int, tuple[str, str]]:
    """Verdict and missing claim by position. Raises when the answer is no use."""
    data = "\n\n".join(
        f"## Item {n}\nSentence: {text}\n" + "\n".join(_context(checker, item))
        for n, (text, item) in enumerate(items)
    )
    answer = await calls.ask(
        system=prompts.CHECK,
        data=data,
        schema=_CHECK_SCHEMA,
        model=CHECK_MODEL,
        task="Judge every item in the data block above.",
    )
    return {v["index"]: (v["verdict"], v.get("missing", "")) for v in answer["verdicts"]}


async def _model_check(calls: Calls, checker: Checker, checked: _Checked) -> str:
    """Upgrade, mark or drop what only has a quote; returns a note when it could not run."""
    items: list[tuple[str, Statement | DiagramEdge]] = []
    for section in checked.draft.sections:
        items += [(s.text, s) for s in section.statements]
    for diagram in checked.draft.diagrams:
        names = {n.id: n.label for n in diagram.nodes}
        items += [
            (f"{names[e.source]} leads to {names[e.target]}: {e.label}", e) for e in diagram.edges
        ]
    # Another reason means code already knows a model cannot settle it.
    open_items = [
        (t, i) for t, i in items if i.status == "quoted" and i.reason in ("", UNIVERSAL_REASON)
    ]
    if not open_items:
        return ""
    try:
        verdicts = await _ask_check(calls, checker, open_items)
    except UsageLimitError:
        raise
    except (LLMError, KeyError, TypeError):
        return "The model check failed; sentences with a quote are marked as not proven."
    for n, (text, item) in enumerate(open_items):
        verdict, missing = verdicts.get(n, ("", ""))
        if verdict == "yes":
            # "only" and "never" stay unproven even when the shown code agrees.
            item.status = "quoted" if item.reason else "supported"
        elif verdict == "partly":
            item.reason = f"{_PARTLY}{missing or 'not stated'}"
        elif verdict == "no":
            item.status, item.reason = "rejected", "the code does not support it"
            if isinstance(item, Statement):
                checked.failures.append(f"{text} -- {item.reason}")
    for section in checked.draft.sections:
        section.statements = [s for s in section.statements if s.status != "rejected"]
    for diagram in checked.draft.diagrams:
        names = {n.id: n.label for n in diagram.nodes}
        diagram.omitted += [
            f"{names[e.source]} to {names[e.target]}: {e.reason}"
            for e in diagram.edges
            if e.status == "rejected"
        ]
        diagram.edges = [e for e in diagram.edges if e.status != "rejected"]
    checked.draft.diagrams = [d for d in checked.draft.diagrams if d.edges]
    return ""


async def _mend(calls: Calls, checker: Checker, checked: _Checked, inputs: list[str]) -> None:
    """One chance to complete or narrow sentences whose quotes show only a part of them."""
    weak = [
        (section, i)
        for section in checked.draft.sections
        for i, s in enumerate(section.statements)
        if s.reason.startswith(_PARTLY)
    ]
    if len(weak) < _MEND_FROM:
        return
    listed = [
        {
            "index": n,
            "text": section.statements[i].text,
            "quotes": [e.model_dump() for e in section.statements[i].evidence],
            "not_shown": section.statements[i].reason.removeprefix(_PARTLY),
        }
        for n, (section, i) in enumerate(weak)
    ]
    try:
        answer = await calls.ask(
            system=prompts.MEND,
            task="Mend the sentences in the data block above.",
            data=f"## Sentences\n{json.dumps(listed, indent=1)}",
            schema=_MEND_SCHEMA,
            model=calls.claude.review_model,
            inputs=inputs,
            read=True,
        )
        mended: dict[int, Statement] = {}
        for item in answer["sentences"]:
            new = checker.statement(Statement(text=item["text"], evidence=item["evidence"]))
            if 0 <= item["index"] < len(weak) and new.status in ("proven", "quoted"):
                mended[item["index"]] = new
        open_items = [(n, s) for n, s in mended.items() if s.status == "quoted" and not s.reason]
        if open_items:
            verdicts = await _ask_check(calls, checker, [(s.text, s) for _, s in open_items])
            for position, (_, statement) in enumerate(open_items):
                if verdicts.get(position, ("", ""))[0] == "yes":
                    statement.status = "supported"
    except UsageLimitError:
        raise
    except (BudgetExceededError, LLMError, ValidationError, KeyError, TypeError):
        return  # the sentences stay as they are, marked as partly supported
    for n, statement in mended.items():
        if statement.status in ("proven", "supported"):
            section, i = weak[n]
            section.statements[i] = statement


# ── Page ─────────────────────────────────────────────────────────────────


async def write_page(
    calls: Calls,
    snapshot: Snapshot,
    page: PlanPage,
    order: int,
    *,
    others: list[PlanPage],
    checked_pages: list[Page] | None = None,
) -> Page:
    """``checked_pages`` is given for the architecture page, which is built on them."""
    result = Page(
        slug=page.slug,
        title=page.title,
        kind=page.kind,
        parent=page.parent,
        order=order,
        purpose=page.purpose,
        modules=page.modules,
    )
    checker = Checker(snapshot)
    data, inputs = _seed(snapshot, page, others)
    result.covers = inputs
    if checked_pages is not None:
        data += "\n\n" + _architecture_seed(snapshot, checked_pages)

    async def attempt(text: str) -> tuple[_Checked, str]:
        answer = await calls.ask(
            system=prompts.WRITE,
            task="Write the page described in the data block above.",
            data=text,
            schema=PAGE_SCHEMA,
            model=calls.claude.review_model,
            inputs=inputs,
            read=True,
        )
        checked = _code_checks(checker, answer)
        return checked, await _model_check(calls, checker, checked)

    try:
        best, note = await attempt(data)
        if best.share > _MAX_REJECTED:
            reasons = "\n".join(f"- {f}" for f in best.failures[:40])
            try:
                again, again_note = await attempt(
                    f"{data}\n\n## Sentences of an earlier draft that failed the checks\n{reasons}"
                )
                if again.share < best.share:
                    best, note = again, again_note
            except BudgetExceededError:
                note = "Not rewritten: the budget is used up."
        await _mend(calls, checker, best, inputs)
    except UsageLimitError:
        raise
    except BudgetExceededError:
        return result.model_copy(update={"state": "failed", "note": "Budget reached."})
    except (LLMError, ValidationError) as exc:
        # The class name only: an error text may carry model or repository content.
        return result.model_copy(
            update={"state": "failed", "note": f"Writing failed ({type(exc).__name__})."}
        )

    draft = best.draft
    result.sections = draft.sections
    result.diagrams = draft.diagrams
    if page.kind == "architecture" and (modules := module_map(snapshot)).edges:
        result.diagrams = [modules, *draft.diagrams]
    result.not_found = draft.not_found
    result.files_read = sorted(
        {e.path for s in draft.sections for st in s.statements for e in st.evidence}
    )
    result.note = note
    if not any(s.statements for s in draft.sections):
        result.state = "failed"
        result.note = f"No statement passed the checks ({len(best.failures)} failed)."
    elif best.share > _MAX_REJECTED:
        result.state = "thin"
        result.note = (
            f"{len(best.failures)} of {best.total} items failed the checks. {note}".strip()
        )
    return result
