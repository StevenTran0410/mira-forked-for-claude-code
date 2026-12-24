"""Check statements and diagram arrows against source lines. No model is involved."""

from __future__ import annotations

import builtins
import keyword
import re
from bisect import bisect_right
from collections.abc import Iterator
from functools import cached_property

from mira.kb.types import (
    Diagram,
    DiagramEdge,
    DiagramNode,
    Evidence,
    Snapshot,
    Statement,
    Symbol,
)

UNIVERSAL_REASON = "universal claim: a quote cannot prove it"

_CALLABLE_KINDS = ("function", "method", "class")
_SELF = ("self", "cls", "this")
_CONSTRUCTORS = ("__init__", "constructor")
_CODE_SPAN = re.compile(r"(`+)(.+?)\1")
_UNIVERSAL = re.compile(r"\b(?:only|never|always|all|every|none)\b", re.IGNORECASE)
_BRANCH = re.compile(
    r"^\s*(?:\}\s*)?(?:async\s+)?(?:if|elif|else|match|case|except|switch|catch|while|for)\b"
)
_IDENT = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")
_LANGUAGE_WORDS = frozenset(keyword.kwlist) | frozenset(dir(builtins)) | {"true", "false", "null"}
_LANGUAGE_WORDS |= {"undefined", "this", "self", "const", "let", "function"}


def normalise(text: str) -> str:
    # Claude's output is cleaned with zero-width spaces, which the source does not have.
    return " ".join(text.replace("\u200b", "").split())


def _word_at(text: str, start: int, part: str) -> bool:
    """Whether ``part`` at ``start`` does not cut an identifier in half."""
    end = start + len(part)
    if start and _is_word(part[0]) and _is_word(text[start - 1]):
        return False
    return not (end < len(text) and _is_word(part[-1]) and _is_word(text[end]))


def _is_word(char: str) -> bool:
    return char.isalnum() or char == "_"


def _occurrences(text: str, part: str) -> Iterator[int]:
    at = text.find(part)
    while at >= 0:
        if _word_at(text, at, part):
            yield at
        at = text.find(part, at + 1)


def contains_word(text: str, part: str) -> bool:
    return bool(part) and next(_occurrences(text, part), None) is not None


_Index = tuple[str, list[int], list[int], list[str]]


def index_text(content: str) -> _Index:
    """Whitespace-normalised text, token offsets, their line numbers, raw lines."""
    lines = content.splitlines()
    tokens: list[str] = []
    offsets: list[int] = []
    numbers: list[int] = []
    size = 0
    for number, line in enumerate(lines, 1):
        for token in line.split():
            offsets.append(size)
            numbers.append(number)
            tokens.append(token)
            size += len(token) + 1
    return " ".join(tokens), offsets, numbers, lines


def _search(
    index: _Index, quote: str, near: int = 0, within: tuple[int, int] | None = None
) -> tuple[int, int] | None:
    """Line range of ``quote``, the occurrence nearest to ``near``."""
    wanted = normalise(quote)
    # A bracket or a comma is in every file and proves nothing.
    if len(wanted.replace(" ", "")) < 4 or not any(map(_is_word, wanted)):
        return None
    text, offsets, numbers, _ = index
    best: tuple[int, int] | None = None
    for at in _occurrences(text, wanted):
        start = numbers[bisect_right(offsets, at) - 1]
        end = numbers[bisect_right(offsets, at + len(wanted) - 1) - 1]
        if within and not (within[0] <= start and end <= within[1]):
            continue
        if best is None or abs(start - near) < abs(best[0] - near):
            best = (start, end)
    return best


def find_quote(content: str, quote: str, near: int = 0) -> tuple[int, int] | None:
    return _search(index_text(content), quote, near)


class Checker:
    """One per snapshot: caches what every check looks up."""

    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.files = {f.path: f for f in snapshot.files()}
        self.dirs = {p.rsplit("/", i)[0] for p in self.files for i in range(1, p.count("/") + 1)}
        self.basenames = {p.rsplit("/", 1)[-1] for p in self.files}
        self.symbols = snapshot.symbols()
        self.names = {s.name for s in self.symbols} | {s.qualname for s in self.symbols}
        self._flat: dict[str, _Index] = {}

    @cached_property
    def imports_between(self) -> set[tuple[str, str]]:
        return {(e.source, e.target) for e in self.snapshot.module_edges()}

    # ── Quotes ───────────────────────────────────────────────────────────

    def _index(self, path: str) -> _Index:
        if path not in self._flat:
            self._flat[path] = index_text(self.snapshot.text(path) or "")
        return self._flat[path]

    def find(
        self, path: str, quote: str, near: int = 0, within: tuple[int, int] | None = None
    ) -> tuple[int, int] | None:
        """Line range of ``quote`` in ``path``, the occurrence nearest to ``near``."""
        return _search(self._index(path), quote, near, within)

    def lines(self, path: str, start: int, end: int) -> list[str]:
        return self._index(path)[3][max(start - 1, 0) : end]

    def locate(self, evidence: Evidence, within: tuple[int, int] | None = None) -> Evidence | None:
        """The evidence with its real line range, or None when path or quote is wrong."""
        path = evidence.path.replace("\\", "/").removeprefix("./")
        if path not in self.files:
            return None
        if not evidence.quote:
            return evidence.model_copy(update={"path": path})
        found = self.find(path, evidence.quote, evidence.start, within)
        if not found:
            return None
        quote = evidence.quote.replace("\u200b", "")
        return Evidence(path=path, start=found[0], end=found[1], quote=quote)

    # ── Identifiers ──────────────────────────────────────────────────────

    def _is_path(self, token: str) -> bool:
        token = token.strip("/")
        if token in self.files or token in self.dirs or token in self.basenames:
            return True
        return "/" in token and any(p.endswith("/" + token) for p in (*self.files, *self.dirs))

    def _is_symbol(self, token: str) -> bool:
        if token in self.names:
            return True
        if "." not in token:
            return False
        owner, last = token.rsplit(".", 1)
        module = owner.replace(".", "/")
        for s in self.symbols:
            stem = s.path.rsplit(".", 1)[0]
            # "module.function", or "package.module.Class.method"
            if s.qualname == last and (stem == module or stem.endswith("/" + module)):
                return True
            full = stem.replace("/", ".") + "." + s.qualname
            if full == token or full.endswith("." + token):
                return True
        dotted = token.replace(".", "/")
        stems = {p.rsplit(".", 1)[0] for p in self.files}
        return any(s == dotted or s.endswith("/" + dotted) for s in stems)

    def _known(self, token: str, cited: list[str]) -> bool:
        core = token.strip().removesuffix("()").lstrip("@").rstrip(":")
        if not core or core in _LANGUAGE_WORDS:
            return True
        if any(contains_word(text, token) or contains_word(text, core) for text in cited):
            return True
        return self._is_path(core) or self._is_symbol(core)

    def unknown_identifiers(self, text: str, evidence: list[Evidence]) -> list[str]:
        """Code spans naming nothing in the facts or in the cited files."""
        cited = [self._index(p)[0] for p in {e.path for e in evidence} if p in self.files]
        unknown = []
        for match in _CODE_SPAN.finditer(text):
            token = normalise(match.group(2))
            if self._known(token, cited):
                continue
            # An expression such as `a = build(x)` is judged by the names in it.
            parts = _IDENT.findall(token)
            if parts and parts != [token] and all(self._known(p, cited) for p in parts):
                continue
            unknown.append(token)
        return unknown

    # ── Statements ───────────────────────────────────────────────────────

    def statement(self, statement: Statement) -> Statement:
        def done(
            status: str, reason: str = "", evidence: list[Evidence] | None = None
        ) -> Statement:
            update: dict[str, object] = {"status": status, "reason": reason}
            if evidence is not None:
                update["evidence"] = evidence
            return statement.model_copy(update=update)

        if not statement.text.strip():
            return done("rejected", "empty statement")
        located = []
        for item in statement.evidence:
            found = self.locate(item)
            if not found:
                what = "path not in the repository" if not self._has(item.path) else "quote not in"
                return done("rejected", f"{what}: {item.path}")
            located.append(found)
        if unknown := self.unknown_identifiers(statement.text, located):
            return done("rejected", "unknown identifier: " + ", ".join(unknown), located)
        status = "quoted" if any(e.quote for e in located) else "unchecked"
        universal = _UNIVERSAL.search(_CODE_SPAN.sub(" ", statement.text))
        return done(status, UNIVERSAL_REASON if universal else "", located)

    def _has(self, path: str) -> bool:
        return path.replace("\\", "/").removeprefix("./") in self.files

    # ── Diagram arrows ───────────────────────────────────────────────────

    def symbol_of(self, node: DiagramNode) -> Symbol | None:
        if not node.symbol:
            return None
        found = [
            s
            for s in self.symbols
            if s.qualname == node.symbol and (not node.path or s.path == node.path)
        ]
        return found[0] if len(found) == 1 else None

    def edge(self, diagram: Diagram, edge: DiagramEdge) -> DiagramEdge:
        nodes = {n.id: n for n in diagram.nodes}

        def done(status: str, reason: str = "", evidence: list[Evidence] | None = None):
            update: dict[str, object] = {"status": status, "reason": reason}
            if evidence is not None:
                update["evidence"] = evidence
            return edge.model_copy(update=update)

        source, target = nodes.get(edge.source), nodes.get(edge.target)
        if not source or not target:
            return done("rejected", "unknown node")
        if diagram.kind == "module_map":
            if (source.label, target.label) in self.imports_between:
                return done("proven")
            return done("rejected", "no import between these modules")
        if diagram.kind == "architecture":
            return self._link(source, target, edge, done)
        if diagram.kind == "flow":
            return self._flow(source, edge, done)
        return self._message(source, target, edge, done)

    def _message(self, source, target, edge, done):
        quotes = [e for e in edge.evidence if e.quote]
        if not quotes:
            return done("unchecked", "no quoted call line")
        sender = self.symbol_of(source)
        if source.symbol and not sender:
            return done("rejected", f"sender not found: {source.symbol}")
        if not sender:
            found = self.locate(quotes[0])
            if not found:
                return done("rejected", "quote not found")
            return done("quoted", "sender is not a symbol in the repository", [found])
        proof = None
        for item in quotes:
            if item.path.replace("\\", "/").removeprefix("./") == sender.path:
                proof = self.locate(item, (sender.start, sender.end))
            if proof:
                break
        if not proof:
            return done("rejected", "quote is not inside the sender")
        if not target.symbol:
            return done("quoted", "target is not a symbol in the repository", [proof])
        callee = self.symbol_of(target)
        if not callee:
            return done("rejected", f"callee not found: {target.symbol}", [proof])
        if callee.name in _CONSTRUCTORS and "." in callee.qualname:
            owner = callee.qualname.rsplit(".", 1)[0]
            classes = [s for s in self.symbols if s.path == callee.path and s.qualname == owner]
            callee = classes[0] if classes else callee
        name = callee.name
        if not contains_word(normalise(proof.quote), name):
            return done("rejected", f"the quote does not name {name}", [proof])

        def here(site) -> bool:
            return site.path == sender.path and site.name == name and proof.start <= site.line

        sites = [
            c for c in self.snapshot.calls(path=sender.path) if here(c) and c.line <= proof.end
        ]
        if not sites:
            return done("quoted", f"no parsed call of {name} at the quoted line", [proof])

        def exact(symbol: Symbol) -> bool:
            return any(
                c.level == "exact" and here(c.site) and c.site.line <= proof.end
                for c in self.snapshot.callers(symbol)
            )

        if exact(callee):
            return done("proven", "", [proof])
        rivals = [s for s in self.symbols if s.name == name and s.kind in _CALLABLE_KINDS]
        for rival in rivals:
            if rival != callee and exact(rival):
                return done("rejected", f"the call goes to {rival.path} {rival.qualname}", [proof])
        if len(rivals) > 1:
            return done("quoted", f"name matches {len(rivals)} definitions", [proof])
        # One definition is not enough: `json.loads` is not the repository's `loads`.
        owner = callee.qualname.rpartition(".")[0]
        for site in sites:
            bare = not site.receiver and callee.kind != "method"
            own = (
                site.receiver in _SELF
                and callee.path == sender.path
                and sender.qualname.startswith(owner + ".")
            )
            if not (bare or own):
                return done("quoted", "receiver not resolved", [proof])
        return done("proven", "", [proof])

    def _flow(self, source: DiagramNode, edge: DiagramEdge, done):
        decision = source.shape == "decision"
        quotes = [e for e in edge.evidence if e.quote]
        if not quotes:
            if decision:
                return done("rejected", "decision without a quoted branch line")
            return done("unchecked", "no quoted line")
        function = self.symbol_of(source)
        if source.symbol and not function:
            return done("rejected", f"function not found: {source.symbol}")
        located = []
        for item in quotes:
            inside = (function.start, function.end) if function else None
            found = self.locate(item, inside)
            if not found or (function and found.path != function.path):
                return done("rejected", "quote not found in the step's function")
            located.append(found)
        if decision and not any(
            _BRANCH.match(line) for e in located for line in self.lines(e.path, e.start, e.end)
        ):
            return done("rejected", "the quoted line is not a branch", located)
        return done("quoted", "", located)

    def _link(self, source: DiagramNode, target: DiagramNode, edge: DiagramEdge, done):
        if (source.label, target.label) in self.imports_between:
            return done("proven")
        located = []
        for item in edge.evidence:
            if not item.quote:
                continue
            found = self.locate(item)
            if not found:
                return done("rejected", "quote not found")
            located.append(found)

        def covers(node: DiagramNode, path: str) -> bool:
            return bool(node.path) and (path == node.path or path.startswith(node.path + "/"))

        ends = [any(covers(n, e.path) for e in located) for n in (source, target)]
        if all(ends) and len({(e.path, e.start) for e in located}) > 1:
            return done("quoted", "", located)
        return done("unchecked", "evidence on one end only", located)

    def diagram(self, diagram: Diagram) -> Diagram:
        edges = [self.edge(diagram, e) for e in diagram.edges]
        if diagram.kind == "sequence":
            latest: dict[str, int] = {}
            for i, edge in enumerate(edges):
                if edge.block or edge.status not in ("proven", "quoted") or not edge.evidence:
                    continue
                line = edge.evidence[0].start
                if line < latest.get(edge.source, 0):
                    edges[i] = edge.model_copy(
                        update={"status": "quoted", "reason": "out of source order"}
                    )
                latest[edge.source] = max(line, latest.get(edge.source, 0))
        return diagram.model_copy(update={"edges": edges})


def check_statement(snapshot: Snapshot, statement: Statement) -> Statement:
    return Checker(snapshot).statement(statement)


def check_edge(snapshot: Snapshot, diagram: Diagram, edge: DiagramEdge) -> DiagramEdge:
    return Checker(snapshot).edge(diagram, edge)
