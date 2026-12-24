"""A tiny repository as facts, a step store and a runner that answers without a model."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mira.claude_code.types import ClaudeRequest, ClaudeResult, ClaudeUsage, RunnerStatus
from mira.kb.facts import FactSnapshot, FactStore
from mira.kb.types import (
    Caller,
    CallSite,
    FileFact,
    ImportFact,
    Module,
    ModuleEdge,
    SearchHit,
    Symbol,
)

API = """\
import json

from app.store import Store, load_user


def handle(request):
    if not request:
        return None
    user = load_user(request)
    store = Store()
    store.save(user)
    return json.dumps(user)
"""

STORE = """\
class Store:
    def save(self, item):
        self.validate(item)
        write_row(item)

    def validate(self, item):
        return bool(item)


def load_user(request):
    return {"id": request}


def write_row(item):
    for key in item:
        print(key)
"""

CACHE = """\
# handle() calls load_user(request) here
class Cache:
    def save(self, item):
        return item


def dumps(value):
    return str(value)
"""

FILES = {"app/api.py": API, "app/store.py": STORE, "app/cache.py": CACHE}


def real_snapshot(
    root: Path, files: dict[str, str] = FILES, commit: str = "a" * 40
) -> FactSnapshot:
    tree = root / f"tree-{commit[:6]}"
    for path, text in files.items():
        target = tree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    store = FactStore(root / "facts.db")
    return store.snapshot(store.index_tree(tree, commit).commit)


def _symbol(path: str, qualname: str, kind: str, start: int, end: int) -> Symbol:
    return Symbol(path, qualname, qualname.rsplit(".", 1)[-1], kind, start, end)


SYMBOLS = [
    _symbol("app/api.py", "handle", "function", 6, 12),
    _symbol("app/store.py", "Store", "class", 1, 7),
    _symbol("app/store.py", "Store.save", "method", 2, 4),
    _symbol("app/store.py", "Store.validate", "method", 6, 7),
    _symbol("app/store.py", "load_user", "function", 10, 11),
    _symbol("app/store.py", "write_row", "function", 14, 16),
    _symbol("app/cache.py", "Cache", "class", 2, 4),
    _symbol("app/cache.py", "Cache.save", "method", 3, 4),
    _symbol("app/cache.py", "dumps", "function", 7, 8),
]

# (path, line, caller, name, receiver, target the facts can prove)
_CALLS = [
    ("app/api.py", 9, "handle", "load_user", "", "app/store.py:load_user"),
    ("app/api.py", 10, "handle", "Store", "", "app/store.py:Store"),
    ("app/api.py", 11, "handle", "save", "store", "app/store.py:Store.save"),
    ("app/api.py", 12, "handle", "dumps", "json", "external"),
    ("app/store.py", 3, "Store.save", "validate", "self", "app/store.py:Store.validate"),
    ("app/store.py", 4, "Store.save", "write_row", "", "app/store.py:write_row"),
    ("app/store.py", 7, "Store.validate", "bool", "", "external"),
    ("app/store.py", 16, "write_row", "print", "", "external"),
]


class FakeSnapshot:
    """The protocol over hand-written facts of ``FILES``."""

    commit = "f" * 40

    def files(self) -> list[FileFact]:
        return [
            FileFact(p, hashlib.sha1(t.encode()).hexdigest(), "python", t.count("\n"), True)
            for p, t in FILES.items()
        ]

    def text(self, path: str) -> str | None:
        return FILES.get(path)

    def symbols(self, path: str | None = None, name: str | None = None) -> list[Symbol]:
        return [s for s in SYMBOLS if path in (None, s.path) and name in (None, s.name)]

    def enclosing(self, path: str, line: int) -> Symbol | None:
        inside = [s for s in self.symbols(path) if s.start <= line <= s.end]
        return min(inside, key=lambda s: s.end - s.start, default=None)

    def imports(self, path: str | None = None) -> list[ImportFact]:
        fact = ImportFact("app/api.py", 3, "app.store", ("Store", "load_user"), "app/store.py")
        return [fact] if path in (None, "app/api.py") else []

    def importers(self, path: str) -> list[ImportFact]:
        return [i for i in self.imports() if i.target == path]

    def calls(self, path: str | None = None, caller: str | None = None) -> list[CallSite]:
        return [
            CallSite(p, line, c, name, receiver)
            for p, line, c, name, receiver, _ in _CALLS
            if path in (None, p) and caller in (None, c)
        ]

    def callers(self, symbol: Symbol) -> list[Caller]:
        wanted = f"{symbol.path}:{symbol.qualname}"
        return [
            Caller(CallSite(p, line, c, name, receiver), "exact", len(self.symbols(name=name)))
            for p, line, c, name, receiver, target in _CALLS
            if target == wanted
        ]

    def search(self, query: str, limit: int = 10) -> list[SearchHit]:
        return []

    def modules(self) -> list[Module]:
        return [
            Module("api", ("app/api.py",), 12),
            Module("storage", ("app/store.py", "app/cache.py"), 24),
        ]

    def module_edges(self) -> list[ModuleEdge]:
        return [ModuleEdge("api", "storage", 1, "app/api.py:3")]

    def entry_points(self) -> list[Symbol]:
        return [SYMBOLS[0]]


class FakeStore:
    def __init__(self) -> None:
        self.steps: dict[str, dict] = {}
        self.rows: list[dict] = []

    def get_step(self, key: str) -> dict | None:
        return self.steps.get(key)

    def save_step(self, key: str, output: dict, cost_usd: float) -> None:
        self.steps[key] = json.loads(json.dumps(output))

    def save(self, kind, platform, owner, repo, commit, body) -> int:
        self.rows.append(
            {
                "id": len(self.rows) + 1,
                "kind": kind,
                "platform": platform,
                "owner": owner,
                "repo": repo,
                "commit": commit,
                "body": json.loads(body.model_dump_json()),
            }
        )
        return len(self.rows)

    def get(self, knowledge_id: int) -> dict | None:
        return next((r for r in self.rows if r["id"] == knowledge_id), None)

    def latest(self, kind, platform, owner, repo) -> dict | None:
        found = [r for r in self.rows if (r["kind"], r["owner"], r["repo"]) == (kind, owner, repo)]
        return found[-1] if found else None


class FakeRunner:
    """``answer(kind, request)`` returns the structured output; kind is plan, page, check or mend."""

    def __init__(self, answer: Callable[[str, ClaudeRequest], Any], cost: float = 0.1) -> None:
        self.answer = answer
        self.cost = cost
        self.requests: list[tuple[str, ClaudeRequest]] = []

    async def run(self, request: ClaudeRequest) -> ClaudeResult:
        properties = (request.json_schema or {})["properties"]
        kinds = {"pages": "plan", "verdicts": "check", "sentences": "mend"}
        kind = next((kind for key, kind in kinds.items() if key in properties), "page")
        self.requests.append((kind, request))
        return ClaudeResult(
            structured=self.answer(kind, request), usage=ClaudeUsage(cost_usd=self.cost)
        )

    async def status(self) -> RunnerStatus:
        return RunnerStatus()

    def count(self, kind: str) -> int:
        return sum(k == kind for k, _ in self.requests)
