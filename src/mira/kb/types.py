"""Shared types of the knowledge core. Facts never come from a model."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import BaseModel, Field

# ── Facts ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FileFact:
    path: str
    blob: str  # git blob hash
    language: str  # "" when no parser covers it
    lines: int
    parsed: bool
    is_test: bool = False
    is_generated: bool = False


@dataclass(frozen=True)
class Symbol:
    path: str
    qualname: str  # "Class.method", without the module
    name: str
    kind: str  # function | method | class | interface | type | variable
    start: int
    end: int
    signature: str = ""


@dataclass(frozen=True)
class ImportFact:
    path: str
    line: int
    module: str  # as written, relative dots kept
    names: tuple[str, ...] = ()
    target: str = ""  # file in the repository, "" when external or unknown


@dataclass(frozen=True)
class CallSite:
    path: str
    line: int
    caller: str  # qualname of the enclosing symbol, "" at module level
    name: str
    receiver: str = ""  # "self", "self.db", "json"; "" for a bare call
    text: str = ""


# exact: one target. candidate: several, or matched by name only. Never shown alike.
Level = Literal["exact", "candidate"]


@dataclass(frozen=True)
class Caller:
    site: CallSite
    level: Level
    definitions: int  # how many symbols share the called name


@dataclass(frozen=True)
class SearchHit:
    path: str
    start: int
    end: int
    symbol: str
    score: float
    snippet: str


@dataclass(frozen=True)
class Module:
    """A directory, merged or split until it is a readable unit of work."""

    name: str
    paths: tuple[str, ...]
    lines: int


@dataclass(frozen=True)
class ModuleEdge:
    source: str
    target: str
    count: int
    example: str  # "path:line" of one import behind the edge


@dataclass
class IndexStats:
    commit: str
    files: int = 0
    parsed: int = 0
    reused: int = 0
    failed: list[str] = field(default_factory=list)
    symbols: int = 0
    seconds: float = 0.0


class Snapshot(Protocol):
    """Read-only facts of one commit."""

    commit: str

    def files(self) -> list[FileFact]: ...
    def text(self, path: str) -> str | None: ...
    def symbols(self, path: str | None = None, name: str | None = None) -> list[Symbol]: ...
    def enclosing(self, path: str, line: int) -> Symbol | None: ...
    def imports(self, path: str | None = None) -> list[ImportFact]: ...
    def importers(self, path: str) -> list[ImportFact]: ...
    def calls(self, path: str | None = None, caller: str | None = None) -> list[CallSite]: ...
    def called_by(self, symbol: Symbol, lines: Collection[int] | None = None) -> list[Symbol]: ...
    def callers(self, symbol: Symbol) -> list[Caller]: ...
    def search(self, query: str, limit: int = 10) -> list[SearchHit]: ...
    def modules(self) -> list[Module]: ...
    def module_edges(self) -> list[ModuleEdge]: ...
    def entry_points(self) -> list[Symbol]: ...


# ── Checked knowledge ────────────────────────────────────────────────────

# proven: code decided it. supported: a quote exists and a second model agreed.
# quoted: the quote exists but does not prove the whole text. unchecked: orientation text.
Status = Literal["proven", "supported", "quoted", "unchecked", "rejected", "stale"]


class Evidence(BaseModel):
    path: str
    start: int = 0
    end: int = 0
    quote: str = ""


class Statement(BaseModel):
    text: str
    evidence: list[Evidence] = Field(default_factory=list)
    status: Status = "unchecked"
    reason: str = ""


class Table(BaseModel):
    columns: list[str]
    rows: list[list[str]]
    evidence: list[Evidence] = Field(default_factory=list)


class Section(BaseModel):
    heading: str
    statements: list[Statement] = Field(default_factory=list)
    tables: list[Table] = Field(default_factory=list)


class DiagramNode(BaseModel):
    id: str
    label: str
    path: str = ""
    symbol: str = ""
    shape: Literal["box", "round", "decision", "store", "external"] = "box"
    group: str = ""


class DiagramEdge(BaseModel):
    source: str
    target: str
    label: str = ""
    evidence: list[Evidence] = Field(default_factory=list)
    status: Status = "unchecked"
    reason: str = ""
    # "alt: cache miss" or "loop: every page"; consecutive edges sharing it form one block.
    block: str = ""


class Diagram(BaseModel):
    kind: Literal["module_map", "sequence", "flow", "architecture"]
    title: str
    nodes: list[DiagramNode] = Field(default_factory=list)
    edges: list[DiagramEdge] = Field(default_factory=list)
    omitted: list[str] = Field(default_factory=list)
    note: str = ""


class Page(BaseModel):
    slug: str
    title: str
    kind: Literal["overview", "architecture", "subsystem", "flow", "guide"] = "subsystem"
    parent: str = ""
    order: int = 0
    purpose: str = ""
    modules: list[str] = Field(default_factory=list)
    sections: list[Section] = Field(default_factory=list)
    diagrams: list[Diagram] = Field(default_factory=list)
    not_found: list[str] = Field(default_factory=list)
    files_read: list[str] = Field(default_factory=list)
    # The files of its modules when it was written, to notice new ones.
    covers: list[str] = Field(default_factory=list)
    state: Literal["ok", "thin", "failed", "stale"] = "ok"
    note: str = ""


class Book(BaseModel):
    owner: str
    repo: str
    platform: str = "github"
    ref: str = ""
    commit: str = ""
    origin: Literal["generated", "imported"] = "generated"
    pages: list[Page] = Field(default_factory=list)
    uncovered_modules: list[str] = Field(default_factory=list)
    cost_usd: float = 0.0


class AuditFinding(BaseModel):
    fingerprint: str
    path: str
    symbol: str = ""
    line: int
    severity: Literal["blocker", "warning", "suggestion"]
    title: str
    body: str
    quote: str
    verdict: Literal["confirmed", "uncertain", "rejected"] = "uncertain"
    reason: str = ""


class AuditUnit(BaseModel):
    module: str
    paths: list[str]
    risk: float
    lines: int = 0
    reasons: list[str] = Field(default_factory=list)
    state: Literal["pending", "covered", "failed", "skipped"] = "pending"
    note: str = ""


class AuditReport(BaseModel):
    owner: str
    repo: str
    platform: str = "github"
    commit: str = ""
    units: list[AuditUnit] = Field(default_factory=list)
    findings: list[AuditFinding] = Field(default_factory=list)
    # Observations about the structure, computed without a model; not defects.
    structural_notes: list[str] = Field(default_factory=list)
    cost_usd: float = 0.0
