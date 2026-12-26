"""Static facts of a repository tree, cached in one SQLite file that can be deleted any time."""

from __future__ import annotations

import builtins
import hashlib
import json
import logging
import os
import posixpath
import re
import sqlite3
import time
import tomllib
import zlib
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator
from dataclasses import asdict, replace
from functools import cached_property
from pathlib import Path
from typing import Any

from mira.kb.parse import LANGUAGES, PARSER_VERSION, Binding, ParsedFile, parse_file
from mira.kb.types import (
    Caller,
    CallSite,
    FileFact,
    ImportFact,
    IndexStats,
    Module,
    ModuleEdge,
    SearchHit,
    Symbol,
)

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 1_000_000
# Every pushed head adds a commit; past this the cache starts over.
MAX_COMMITS = 300
MODULE_MAX_LINES = 4000
MODULE_MIN_LINES = 300
_REMAINDER_LINES = 80

_VENDORED = {
    ".git",
    ".codegraph",
    ".perspecular",
    "node_modules",
    "bower_components",
    ".venv",
    "venv",
    "site-packages",
    "__pycache__",
    "vendor",
    "third_party",
    "dist",
    "build",
    "target",
    "coverage",
    ".next",
    ".nuxt",
    ".tox",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
}
_TEST_DIRS = {"test", "tests", "__tests__", "__mocks__", "e2e"}
_TEST_NAME = re.compile(r"^(test_.*\.py|.*_test\.\w+|conftest\.py|.*\.(test|spec)\.[cm]?[jt]sx?)$")
_GENERATED_NAME = re.compile(
    r"(_pb2(_grpc)?\.pyi?|\.min\.(js|css)|\.generated\.\w+|\.lock|package-lock\.json|pnpm-lock\.yaml)$"
)
_GENERATED_HEADER = re.compile(r"@generated|do not edit|auto-?generated", re.IGNORECASE)
_OTHER_CODE = {
    ".go", ".java", ".rs", ".rb", ".php", ".cs", ".c", ".cc", ".cpp", ".h", ".hpp", ".kt",
    ".swift", ".scala", ".sh", ".sql", ".vue", ".svelte",
}  # fmt: skip
_SCRIPT_SUFFIXES = (".ts", ".tsx", ".d.ts", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".json")

# A name-only hit on these says nothing: they are mostly dict, list, str and client methods.
_COMMON_NAMES = frozenset(
    {
        "add",
        "all",
        "any",
        "append",
        "apply",
        "bind",
        "call",
        "cancel",
        "catch",
        "clear",
        "close",
        "commit",
        "concat",
        "copy",
        "count",
        "debug",
        "decode",
        "delete",
        "discard",
        "dump",
        "dumps",
        "encode",
        "endswith",
        "error",
        "every",
        "exec",
        "execute",
        "exists",
        "extend",
        "filter",
        "find",
        "format",
        "forEach",
        "get",
        "group",
        "has",
        "includes",
        "index",
        "info",
        "insert",
        "items",
        "join",
        "keys",
        "load",
        "loads",
        "log",
        "lower",
        "map",
        "match",
        "max",
        "min",
        "next",
        "open",
        "pop",
        "push",
        "read",
        "reduce",
        "remove",
        "replace",
        "result",
        "run",
        "save",
        "search",
        "send",
        "set",
        "setdefault",
        "slice",
        "some",
        "sort",
        "split",
        "start",
        "startswith",
        "stop",
        "strip",
        "submit",
        "sum",
        "test",
        "then",
        "toString",
        "update",
        "upper",
        "values",
        "wait",
        "warn",
        "warning",
        "write",
    }
)
_BUILTINS = frozenset(dir(builtins))

_SCHEMA = """
CREATE TABLE meta (version INTEGER NOT NULL);
CREATE TABLE blobs (blob TEXT, language TEXT, lines INTEGER, parsed INTEGER, generated INTEGER,
    symbols INTEGER, facts BLOB, content BLOB, PRIMARY KEY (blob, language));
CREATE TABLE commits (commit_id TEXT PRIMARY KEY, ref TEXT, seq INTEGER);
CREATE TABLE manifest (commit_id TEXT, path TEXT, blob TEXT, language TEXT,
    PRIMARY KEY (commit_id, path));
CREATE TABLE indexed (path TEXT, blob TEXT, PRIMARY KEY (path, blob));
CREATE TABLE docs (id INTEGER PRIMARY KEY, path TEXT, blob TEXT, start INTEGER, end INTEGER,
    symbol TEXT, key TEXT);
CREATE INDEX docs_key ON docs (key);
CREATE VIRTUAL TABLE fts USING fts5(name, path, body, content='',
    tokenize="unicode61 tokenchars '_'");
"""

_WORD = re.compile(r"\w+")
_PART = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+|[^\W\d_A-Za-z]+")

# Resolution results besides a (path, qualname) symbol: a repo module, or code outside the repo.
_Entity = tuple[str, ...]
_EXTERNAL: _Entity = ("external",)


def tokens(text: str) -> list[str]:
    """Words of a text, each identifier kept whole and also split into its parts."""
    out: list[str] = []
    for word in _WORD.findall(text):
        whole = word.lower()
        out.append(whole)
        parts = [p.lower() for p in _PART.findall(word)]
        if parts != [whole]:
            out.extend(parts)
    return out


def blob_hash(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def is_test_file(path: str) -> bool:
    """A file of tests, unlike a tool or helper that lies in a test folder."""
    return bool(_TEST_NAME.match(path.rpartition("/")[2]))


def is_test_path(path: str) -> bool:
    return any(d in _TEST_DIRS for d in path.split("/")[:-1]) or is_test_file(path)


def _walk(root: Path) -> Iterator[tuple[str, Path]]:
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _VENDORED)
        for name in sorted(files):
            full = Path(current, name)
            # A link in an unpacked archive may point outside the tree.
            if not full.is_symlink():
                yield full.relative_to(root).as_posix(), full


def _decode(data: bytes) -> str:
    return data.decode("utf-8-sig", "replace").replace("\r\n", "\n")


def _documents(facts: ParsedFile, text: str) -> list[tuple[int, int, str, str]]:
    """Search documents as (start, end, symbol, body); together they hold every line."""
    lines = text.split("\n")
    if lines and not lines[-1]:
        lines.pop()
    owner: list[int | None] = [None] * len(lines)
    ordered = sorted(enumerate(facts.symbols), key=lambda s: (s[1].start, -s[1].end))
    for index, symbol in ordered:
        for row in range(symbol.start - 1, min(symbol.end, len(lines))):
            owner[row] = index
    docs = []
    for index, symbol in ordered:
        rows = range(symbol.start - 1, min(symbol.end, len(lines)))
        if symbol.kind in ("class", "interface", "variable"):
            # Members have their own documents; repeating them would drown the class in them.
            rows_kept = [r for r in rows if owner[r] == index or r == rows.start]
        else:
            rows_kept = list(rows)
        body = "\n".join(lines[r] for r in rows_kept)
        docs.append((symbol.start, symbol.end, symbol.qualname, body))
    rest = [row for row, who in enumerate(owner) if who is None and lines[row].strip()]
    for i in range(0, len(rest), _REMAINDER_LINES):
        chunk = rest[i : i + _REMAINDER_LINES]
        docs.append((chunk[0] + 1, chunk[-1] + 1, "", "\n".join(lines[r] for r in chunk)))
    return docs


def _dump(facts: ParsedFile) -> bytes:
    data = asdict(facts)
    for key in ("symbols", "imports", "calls"):
        for item in data[key]:
            del item["path"]
    return zlib.compress(json.dumps(data, separators=(",", ":")).encode())


def _load(path: str, blob: bytes) -> ParsedFile:
    data: dict[str, Any] = json.loads(zlib.decompress(blob))
    data["symbols"] = [Symbol(path=path, **s) for s in data["symbols"]]
    data["imports"] = [
        ImportFact(path=path, **{**i, "names": tuple(i["names"])}) for i in data["imports"]
    ]
    data["calls"] = [CallSite(path=path, **c) for c in data["calls"]]
    data["bindings"] = [Binding(**b) for b in data["bindings"]]
    data["marks"] = [tuple(m) for m in data["marks"]]
    return ParsedFile(**data)


class FactStore:
    """One SQLite file per repository; parse results are shared by every commit."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, timeout=60, check_same_thread=False)
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        try:
            row = self._db.execute("SELECT version FROM meta").fetchone()
        except sqlite3.OperationalError:
            row = None
        if row == (PARSER_VERSION,):
            return
        if row is not None:
            self._drop()
        self._db.executescript(_SCHEMA)
        with self._db:
            self._db.execute("INSERT INTO meta VALUES (?)", (PARSER_VERSION,))

    def _drop(self) -> None:
        # Only a cache: rebuilding is cheaper and safer than migrating or pruning it.
        self._db.close()
        self.path.unlink()
        self._db = sqlite3.connect(self.path, timeout=60, check_same_thread=False)

    def close(self) -> None:
        self._db.close()

    def forget_branches(self) -> None:
        """Make the next index of a branch read its files again."""
        with self._db:
            self._db.execute("DELETE FROM commits WHERE ref != ''")

    def index_tree(
        self,
        root: Path,
        commit: str,
        ref: str = "",
        ignores: Callable[[str], bool] | None = None,
    ) -> IndexStats:
        """Index a plain directory as `commit`. An empty commit is named after its content."""
        started = time.perf_counter()
        root = Path(root)
        if not root.is_dir():
            raise NotADirectoryError(str(root))
        if self._db.execute("SELECT COUNT(*) FROM commits").fetchone()[0] >= MAX_COMMITS:
            self._drop()
            self._ensure_schema()
        stats = IndexStats(commit=commit)
        entries: list[tuple[str, str, str]] = []
        own = self.path.resolve()
        with self._db:
            for path, full in _walk(root):
                if ignores and ignores(path):
                    continue
                try:
                    if full.stat().st_size > MAX_FILE_BYTES or full.resolve() == own:
                        continue
                    data = full.read_bytes()
                except OSError:
                    logger.warning("cannot read %s", path)
                    stats.failed.append(path)
                    continue
                if b"\0" in data[:8192]:
                    continue
                entries.append((path, *self._add_file(path, data, stats)))
            if not commit:
                listing = "".join(f"{p}\0{b}\n" for p, b, _ in entries)
                stats.commit = "tree-" + blob_hash(listing.encode())[:12]
            # A pull request head can be a commit of the branch and must not hide that.
            known = self._db.execute(
                "SELECT ref FROM commits WHERE commit_id = ?", (stats.commit,)
            ).fetchone()
            ref = ref or (known[0] if known else "")
            self._db.execute("DELETE FROM manifest WHERE commit_id = ?", (stats.commit,))
            self._db.executemany(
                "INSERT INTO manifest VALUES (?, ?, ?, ?)",
                [(stats.commit, *entry) for entry in entries],
            )
            self._db.execute(
                "INSERT OR REPLACE INTO commits VALUES "
                "(?, ?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM commits))",
                (stats.commit, ref),
            )
        stats.files = len(entries)
        stats.seconds = time.perf_counter() - started
        return stats

    def _add_file(self, path: str, data: bytes, stats: IndexStats) -> tuple[str, str]:
        blob = blob_hash(data)
        language = LANGUAGES.get(posixpath.splitext(path)[1].lower(), "")
        row = self._db.execute(
            "SELECT parsed, symbols, facts FROM blobs WHERE blob = ? AND language = ?",
            (blob, language),
        ).fetchone()
        facts: ParsedFile | None = None
        if row is None:
            text = _decode(data)
            if language:
                facts = parse_file(path, text.encode(), language)
                stats.parsed += 1
            else:
                facts = ParsedFile(language="", parsed=False)
            generated = any(_GENERATED_HEADER.search(line) for line in text.split("\n", 5)[:5])
            row = (facts.parsed, len(facts.symbols), None)
            self._db.execute(
                "INSERT INTO blobs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    blob,
                    language,
                    text.count("\n") + (not text.endswith("\n") and bool(text)),
                    facts.parsed,
                    generated,
                    len(facts.symbols),
                    _dump(facts),
                    zlib.compress(text.encode()),
                ),
            )
        elif language:
            stats.reused += 1
        if language and not row[0]:
            stats.failed.append(path)
        stats.symbols += row[1]
        self._add_documents(path, blob, data, facts or _load(path, row[2]))
        return blob, language

    def _add_documents(self, path: str, blob: str, data: bytes, facts: ParsedFile) -> None:
        cursor = self._db.execute("INSERT OR IGNORE INTO indexed VALUES (?, ?)", (path, blob))
        if not cursor.rowcount:
            return
        path_words = " ".join(tokens(path))
        for start, end, symbol, body in _documents(facts, _decode(data)):
            key = symbol.rpartition(".")[2].lower()
            doc = self._db.execute(
                "INSERT INTO docs (path, blob, start, end, symbol, key) VALUES (?, ?, ?, ?, ?, ?)",
                (path, blob, start, end, symbol, key),
            ).lastrowid
            self._db.execute(
                "INSERT INTO fts (rowid, name, path, body) VALUES (?, ?, ?, ?)",
                (doc, " ".join(tokens(symbol)), path_words, " ".join(tokens(body))),
            )

    def snapshot(self, commit_or_ref: str) -> FactSnapshot:
        row = self._db.execute(
            "SELECT commit_id FROM commits WHERE commit_id = ? OR ref = ? "
            "ORDER BY commit_id = ? DESC, seq DESC LIMIT 1",
            (commit_or_ref, commit_or_ref, commit_or_ref),
        ).fetchone()
        if row is None or not commit_or_ref:
            raise KeyError(f"not indexed: {commit_or_ref}")
        return FactSnapshot(self._db, row[0])

    def ref_of(self, commit: str) -> str:
        row = self._db.execute("SELECT ref FROM commits WHERE commit_id = ?", (commit,)).fetchone()
        return row[0] if row else ""

    def latest(self, ref: str = "") -> FactSnapshot | None:
        """The newest commit of ``ref``, else of any branch, else a pull request head."""
        row = self._db.execute(
            "SELECT commit_id FROM commits ORDER BY ref = ? DESC, ref != '' DESC, seq DESC LIMIT 1"
            if ref
            else "SELECT commit_id FROM commits ORDER BY ref != ? DESC, seq DESC LIMIT 1",
            (ref,),
        ).fetchone()
        return FactSnapshot(self._db, row[0]) if row else None


class _ModuleResolver:
    """Import specifier to repository file, decided over the whole file set."""

    def __init__(self, files: set[str], configs: dict[str, str]) -> None:
        self.files = files
        self.configs = configs
        self.dirs = {""}
        for path in files:
            parent = posixpath.dirname(path)
            while parent not in self.dirs:
                self.dirs.add(parent)
                parent = posixpath.dirname(parent)
        self.packages = {posixpath.dirname(p) for p in files if p.endswith("/__init__.py")}
        roots = {""}
        roots.update(
            posixpath.dirname(d) for d in self.packages if posixpath.dirname(d) not in self.packages
        )
        for path in files:
            if posixpath.basename(path) in ("pyproject.toml", "setup.py"):
                project = posixpath.dirname(path)
                roots.update((project, posixpath.join(project, "src")))
        roots.update(d for d in self.dirs if posixpath.basename(d) == "src")
        self.roots = sorted(r for r in roots if r in self.dirs)
        self._tsconfigs: dict[str, tuple[str, dict[str, list[str]]]] = {}
        self._order: dict[str, list[str]] = {}

    # ── Python ──────────────────────────────────────────────────────────

    def _search_roots(self, importer: str) -> list[str]:
        here = posixpath.dirname(importer)
        if here not in self._order:
            mine = here.split("/")

            def distance(root: str) -> tuple[int, int, str]:
                shared = 0
                for a, b in zip(mine, root.split("/"), strict=False):
                    if a != b:
                        break
                    shared += 1
                return (-shared, len(root), root)

            ordered = sorted(self.roots, key=distance)
            # A script outside any package imports its neighbours by bare name.
            self._order[here] = ordered if here in self.packages else [here, *ordered]
        return self._order[here]

    def _py_file(self, base: str) -> str:
        for candidate in (f"{base}/__init__.py", f"{base}.py", f"{base}.pyi"):
            candidate = candidate.lstrip("/")
            if candidate in self.files:
                return candidate
        return ""

    def python(self, importer: str, module: str, name: str = "") -> str | None:
        """File of `module` (or of its submodule `name`); "" if unfound here, None if external."""
        level = len(module) - len(module.lstrip("."))
        parts = [p for p in module[level:].split(".") if p]
        if level:
            base = posixpath.dirname(importer).split("/") if "/" in importer else []
            if level - 1 > len(base):
                return ""
            bases = [posixpath.join(*base[: len(base) - level + 1], *parts, "")[:-1]]
        else:
            bases = [posixpath.join(root, *parts) for root in self._search_roots(importer)]
        for base_path in bases:
            if name and name != "*":
                found = self._py_file(posixpath.join(base_path, name))
                if found:
                    return found
            found = self._py_file(base_path)
            if found:
                return found
        if level or any(posixpath.join(r, parts[0]) in self.dirs for r in self.roots):
            return ""
        return None

    # ── TypeScript / JavaScript ─────────────────────────────────────────

    def _script_file(self, base: str) -> str:
        base = posixpath.normpath(base)
        if base.startswith(".."):
            return ""
        base = "" if base == "." else base
        if base in self.files:
            return base
        stem, ext = posixpath.splitext(base)
        # ESM TypeScript imports the emitted ".js" name.
        stems = [base, stem] if ext in (".js", ".jsx", ".mjs", ".cjs") else [base]
        for candidate in [s + e for s in stems if s for e in _SCRIPT_SUFFIXES] + [
            posixpath.join(base, "index" + e) for e in _SCRIPT_SUFFIXES
        ]:
            if candidate in self.files:
                return candidate
        return ""

    def _read_config(self, path: str, seen: set[str]) -> tuple[str, dict[str, list[str]]]:
        """(baseUrl directory, alias -> targets from the repository root) of one tsconfig."""
        if path in seen or path not in self.configs:
            return "", {}
        seen.add(path)
        # Strings are matched first so that "//" and "/*" inside them survive.
        cleaned = re.sub(
            r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/',
            lambda m: m.group(1) or "",
            self.configs[path],
            flags=re.DOTALL,
        )
        try:
            data = json.loads(re.sub(r",(\s*[}\]])", r"\1", cleaned))
            options = data.get("compilerOptions") or {}
            here = posixpath.dirname(path)
            extends = data.get("extends") or []
            base_url = ""
            paths: dict[str, list[str]] = {}
            for parent in [extends] if isinstance(extends, str) else extends:
                if parent.startswith("."):
                    target = posixpath.normpath(posixpath.join(here, parent))
                    target = target if target in self.configs else target + ".json"
                    url, inherited = self._read_config(target, seen)
                    base_url, paths = url or base_url, {**paths, **inherited}
            if "baseUrl" in options:
                base_url = posixpath.normpath(posixpath.join(here, options["baseUrl"]))
            anchor = base_url if "baseUrl" in options else here
            for alias, targets in (options.get("paths") or {}).items():
                paths[alias] = [posixpath.normpath(posixpath.join(anchor, t)) for t in targets]
            if not paths:
                for reference in data.get("references") or []:
                    target = posixpath.normpath(posixpath.join(here, reference["path"]))
                    target = target if target in self.configs else f"{target}/tsconfig.json"
                    url, referenced = self._read_config(target, seen)
                    base_url, paths = base_url or url, {**referenced, **paths}
        except (ValueError, TypeError, KeyError, AttributeError):
            logger.warning("unreadable config %s", path)
            return "", {}
        return base_url, paths

    def _tsconfig(self, importer: str) -> tuple[str, dict[str, list[str]]]:
        folder = posixpath.dirname(importer)
        while True:
            for name in ("tsconfig.json", "jsconfig.json"):
                path = posixpath.join(folder, name)
                if path in self.configs:
                    if path not in self._tsconfigs:
                        self._tsconfigs[path] = self._read_config(path, set())
                    return self._tsconfigs[path]
            if not folder:
                return "", {}
            folder = posixpath.dirname(folder)

    def script(self, importer: str, spec: str) -> str | None:
        if spec.startswith("."):
            return self._script_file(posixpath.join(posixpath.dirname(importer), spec))
        base_url, paths = self._tsconfig(importer)
        for alias in sorted(paths, key=lambda a: (-len(a.partition("*")[0]), a)):
            prefix, star, suffix = alias.partition("*")
            if star:
                if not (spec.startswith(prefix) and spec.endswith(suffix)):
                    continue
                middle = spec[len(prefix) : len(spec) - len(suffix)]
            elif spec == alias:
                middle = ""
            else:
                continue
            for target in paths[alias]:
                found = self._script_file(target.replace("*", middle))
                if found:
                    return found
            return ""
        if base_url:
            found = self._script_file(posixpath.join(base_url, spec))
            if found:
                return found
        return "" if spec.startswith(("@/", "~", "#")) else None

    def target(self, importer: str, module: str, name: str = "") -> str | None:
        if importer.endswith((".py", ".pyi")):
            return self.python(importer, module, name)
        return self.script(importer, module)


class FactSnapshot:
    """Read-only facts of one commit; implements `mira.kb.types.Snapshot`."""

    def __init__(self, db: sqlite3.Connection, commit: str) -> None:
        self._db = db
        self.commit = commit
        self._walking: set[tuple[str, str, str]] = set()

    # ── loading ─────────────────────────────────────────────────────────

    @cached_property
    def _files(self) -> dict[str, FileFact]:
        rows = self._db.execute(
            "SELECT m.path, m.blob, m.language, b.lines, b.parsed, b.generated FROM manifest m "
            "JOIN blobs b ON b.blob = m.blob AND b.language = m.language "
            "WHERE m.commit_id = ? ORDER BY m.path",
            (self.commit,),
        )
        return {
            path: FileFact(
                path,
                blob,
                language,
                lines,
                bool(parsed),
                is_test=is_test_path(path),
                is_generated=bool(generated) or bool(_GENERATED_NAME.search(path)),
            )
            for path, blob, language, lines, parsed, generated in rows
        }

    @cached_property
    def _facts(self) -> dict[str, ParsedFile]:
        rows = self._db.execute(
            "SELECT m.path, b.facts FROM manifest m "
            "JOIN blobs b ON b.blob = m.blob AND b.language = m.language "
            "WHERE m.commit_id = ? AND m.language != '' ORDER BY m.path",
            (self.commit,),
        )
        return {path: _load(path, facts) for path, facts in rows}

    @cached_property
    def _modules_of(self) -> _ModuleResolver:
        configs = {
            p: self.text(p) or ""
            for p in self._files
            if re.fullmatch(r"[jt]sconfig[\w.-]*\.json", posixpath.basename(p))
        }
        return _ModuleResolver(set(self._files), configs)

    @cached_property
    def _symbols(self) -> dict[tuple[str, str], Symbol]:
        out: dict[tuple[str, str], Symbol] = {}
        for path, facts in self._facts.items():
            for symbol in facts.symbols:
                out.setdefault((path, symbol.qualname), symbol)
        return out

    @cached_property
    def _by_name(self) -> dict[str, list[Symbol]]:
        out: dict[str, list[Symbol]] = defaultdict(list)
        for symbol in self._symbols.values():
            out[symbol.name].append(symbol)
        return out

    @cached_property
    def _bindings(self) -> dict[str, dict[tuple[str, str], Binding]]:
        """path -> (scope, local name) -> import binding; star imports keep their module."""
        out: dict[str, dict[tuple[str, str], Binding]] = {}
        for path, facts in self._facts.items():
            table: dict[tuple[str, str], Binding] = {}
            for b in facts.bindings:
                key = f"*{b.module}" if b.local == "*" else b.local
                table[(b.scope, key)] = b
            out[path] = table
        return out

    @cached_property
    def _imports(self) -> list[ImportFact]:
        out: list[ImportFact] = []
        for path, facts in self._facts.items():
            resolver = self._modules_of
            for fact in facts.imports:
                if not path.endswith((".py", ".pyi")) or not fact.names:
                    out.append(replace(fact, target=resolver.target(path, fact.module) or ""))
                    continue
                # "from pkg import a, b" may name two submodules: one fact per file.
                groups: dict[str, list[str]] = defaultdict(list)
                for name in fact.names:
                    groups[resolver.python(path, fact.module, name) or ""].append(name)
                out.extend(
                    replace(fact, names=tuple(names), target=target)
                    for target, names in groups.items()
                )
        return out

    # ── name resolution ─────────────────────────────────────────────────

    def _binding(self, path: str, scope: str, name: str) -> Binding | None:
        table = self._bindings.get(path, {})
        while scope:
            if (scope, name) in table:
                return table[(scope, name)]
            scope = scope.rpartition(".")[0]
        return table.get(("", name))

    def _bound(self, path: str, binding: Binding, seen: set[tuple[str, str]]) -> _Entity | None:
        is_python = path.endswith((".py", ".pyi"))
        name = binding.imported
        target = self._modules_of.target(path, binding.module, name if is_python else "")
        if target is None:
            return _EXTERNAL
        if not target:
            return None
        if not name:
            return ("module", target)
        if is_python and posixpath.splitext(target)[0].removesuffix("/__init__").endswith(
            f"/{name}"
        ):
            # The name resolved to a submodule file, unless the package itself defines it.
            base = self._modules_of.python(path, binding.module)
            if base != target:
                return ("module", target)
        return self._lookup(target, name, seen)

    def _lookup(self, path: str, name: str, seen: set[tuple[str, str]]) -> _Entity | None:
        """What `name` means as an attribute of the module in `path`, following re-exports."""
        if (path, name) in seen:
            return None
        seen.add((path, name))
        if (path, name) in self._symbols:
            return ("symbol", path, name)
        binding = self._bindings.get(path, {}).get(("", name))
        if binding is not None:
            return self._bound(path, binding, seen)
        for (scope, key), star in self._bindings.get(path, {}).items():
            if not scope and key.startswith("*"):
                target = self._modules_of.target(path, star.module)
                found = self._lookup(target, name, seen) if target else None
                if found:
                    return found
        facts = self._facts.get(path)
        if name == "default" and facts and facts.default_export:
            return self._lookup(path, facts.default_export, seen)
        if path.endswith("__init__.py"):
            sub = self._modules_of.python(path, ".", name)
            if sub and sub != path:
                return ("module", sub)
        return None

    def _method(self, path: str, cls: str, name: str) -> _Entity | None:
        """`name` on a class or object, walking the base classes that are in the repository."""
        # A base written as "class A(A.B)" leads back here through name resolution.
        if (path, cls, name) in self._walking:
            return None
        self._walking.add((path, cls, name))
        try:
            return self._inherited(path, cls, name)
        finally:
            self._walking.discard((path, cls, name))

    def _inherited(self, path: str, cls: str, name: str) -> _Entity | None:
        if (path, f"{cls}.{name}") in self._symbols:
            return ("symbol", path, f"{cls}.{name}")
        external = False
        for base in self._facts[path].bases.get(cls, []):
            entity = self._expression(path, "", base)
            if entity == _EXTERNAL:
                external = True
            elif entity and entity[0] == "symbol":
                found = self._method(entity[1], entity[2], name)
                if found and found != _EXTERNAL:
                    return found
        return _EXTERNAL if external and name.startswith("__") else None

    def _member(self, entity: _Entity, name: str) -> _Entity | None:
        if entity == _EXTERNAL:
            return _EXTERNAL
        if entity[0] == "module":
            return self._lookup(entity[1], name, set())
        if self._symbols[(entity[1], entity[2])].kind in ("class", "variable"):
            return self._method(entity[1], entity[2], name)
        return None

    def _name(self, path: str, scope: str, name: str) -> _Entity | None:
        """A bare name: nested function, local import, module symbol, then module import."""
        table = self._bindings.get(path, {})
        outer = scope
        while outer:
            symbol = self._symbols.get((path, outer))
            if symbol and symbol.kind in ("function", "method"):
                if (path, f"{outer}.{name}") in self._symbols:
                    return ("symbol", path, f"{outer}.{name}")
                if (outer, name) in table:
                    return self._bound(path, table[(outer, name)], set())
            outer = outer.rpartition(".")[0]
        if (path, name) in self._symbols:
            return ("symbol", path, name)
        if ("", name) in table:
            return self._bound(path, table[("", name)], set())
        for (where, key), star in table.items():
            if not where and key.startswith("*"):
                target = self._modules_of.target(path, star.module)
                found = self._lookup(target, name, set()) if target else None
                if found:
                    return found
        return None

    def _expression(self, path: str, scope: str, dotted: str) -> _Entity | None:
        parts = dotted.split(".")
        entity: _Entity | None = None
        used = 1
        for size in range(len(parts), 0, -1):
            binding = self._binding(path, scope, ".".join(parts[:size]))
            if binding:
                entity, used = self._bound(path, binding, set()), size
                break
        else:
            entity = self._name(path, scope, parts[0])
        for part in parts[used:]:
            if entity is None:
                return None
            entity = self._member(entity, part)
        return entity

    def _enclosing_class(self, path: str, scope: str) -> str:
        while scope:
            symbol = self._symbols.get((path, scope))
            if symbol and symbol.kind in ("class", "variable"):
                return scope
            scope = scope.rpartition(".")[0]
        return ""

    def _resolve(self, site: CallSite, shadowed: bool) -> _Entity | None:
        path, receiver = site.path, site.receiver
        if receiver in ("self", "this", "cls"):
            cls = self._enclosing_class(path, site.caller)
            return self._method(path, cls, site.name) if cls else None
        if receiver in ("super", "super()"):
            cls = self._enclosing_class(path, site.caller)
            for base in self._facts[path].bases.get(cls, []):
                entity = self._expression(path, "", base)
                if entity == _EXTERNAL:
                    return _EXTERNAL
                if entity and entity[0] == "symbol":
                    found = self._method(entity[1], entity[2], site.name)
                    if found:
                        return found
            return None
        if receiver[:1] in ('"', "[", "{", "("):
            return _EXTERNAL if receiver[:1] != "(" else None
        if shadowed:
            return None
        if not receiver:
            return self._name(path, site.caller, site.name)
        entity = self._expression(path, site.caller, receiver)
        return self._member(entity, site.name) if entity else None

    @cached_property
    def _calls_by_name(self) -> dict[str, list[tuple[CallSite, bool]]]:
        out: dict[str, list[tuple[CallSite, bool]]] = defaultdict(list)
        for facts in self._facts.values():
            shadowed = set(facts.shadowed)
            for index, site in enumerate(facts.calls):
                out[site.name].append((site, index in shadowed))
        return out

    @cached_property
    def _aliases(self) -> dict[str, set[str]]:
        """Imported name -> the other names it is called by."""
        out: dict[str, set[str]] = defaultdict(set)
        for path, table in self._bindings.items():
            for binding in table.values():
                name = binding.imported
                if name == "default":
                    target = self._modules_of.target(path, binding.module)
                    name = self._facts[target].default_export if target in self._facts else ""
                if name and name != binding.local:
                    out[name].add(binding.local)
        return out

    # ── Snapshot protocol ───────────────────────────────────────────────

    def files(self) -> list[FileFact]:
        return list(self._files.values())

    def text(self, path: str) -> str | None:
        row = self._db.execute(
            "SELECT b.content FROM manifest m JOIN blobs b ON b.blob = m.blob "
            "AND b.language = m.language WHERE m.commit_id = ? AND m.path = ?",
            (self.commit, path),
        ).fetchone()
        return zlib.decompress(row[0]).decode() if row else None

    def symbols(self, path: str | None = None, name: str | None = None) -> list[Symbol]:
        if path is not None:
            facts = self._facts.get(path)
            found = [s for s in facts.symbols if name in (None, s.name)] if facts else []
        elif name is not None:
            found = list(self._by_name.get(name, []))
        else:
            found = [s for facts in self._facts.values() for s in facts.symbols]
        return sorted(found, key=lambda s: (s.path, s.start, s.qualname))

    def enclosing(self, path: str, line: int) -> Symbol | None:
        inside = [s for s in self.symbols(path) if s.start <= line <= s.end]
        return min(inside, key=lambda s: (s.end - s.start, -s.start), default=None)

    def imports(self, path: str | None = None) -> list[ImportFact]:
        return [i for i in self._imports if path is None or i.path == path]

    def importers(self, path: str) -> list[ImportFact]:
        return [i for i in self._imports if i.target == path]

    def calls(self, path: str | None = None, caller: str | None = None) -> list[CallSite]:
        if path is not None:
            facts = self._facts.get(path)
            sites = facts.calls if facts else []
        else:
            sites = [c for facts in self._facts.values() for c in facts.calls]
        return [c for c in sites if caller is None or c.caller == caller]

    def links(self) -> Iterator[tuple[CallSite, Symbol]]:
        """Every call whose one target in the repository is certain."""
        for facts in self._facts.values():
            shadowed = set(facts.shadowed)
            for index, site in enumerate(facts.calls):
                entity = self._resolve(site, index in shadowed)
                if entity and entity[0] == "symbol":
                    target = self._symbols.get((entity[1], entity[2]))
                    if target is not None:
                        yield site, target

    def called_by(self, symbol: Symbol, lines: Collection[int] | None = None) -> list[Symbol]:
        """Repository functions a function calls, those called on ``lines`` first."""
        facts = self._facts.get(symbol.path)
        if facts is None:
            return []
        shadowed = set(facts.shadowed)
        found: dict[tuple[str, str], tuple[bool, int, Symbol]] = {}
        for index, site in enumerate(facts.calls):
            if not symbol.start <= site.line <= symbol.end:
                continue
            entity = self._resolve(site, index in shadowed)
            target = (
                self._symbols.get((entity[1], entity[2]))
                if entity and entity[0] == "symbol"
                else None
            )
            if target is None or target == symbol or target.kind == "class":
                continue
            rank = (lines is not None and site.line not in lines, site.line, target)
            key = (target.path, target.qualname)
            if key not in found or rank[:2] < found[key][:2]:
                found[key] = rank
        return [target for *_, target in sorted(found.values(), key=lambda r: r[:2])]

    def callers(self, symbol: Symbol) -> list[Caller]:
        definitions = len(self._by_name.get(symbol.name, []))
        target = ("symbol", symbol.path, symbol.qualname)
        is_python = symbol.path.endswith((".py", ".pyi"))
        out: list[Caller] = []
        for name in {symbol.name, *self._aliases.get(symbol.name, ())}:
            for site, shadowed in self._calls_by_name.get(name, []):
                entity = self._resolve(site, shadowed)
                if entity == target:
                    out.append(Caller(site, "exact", definitions))
                    continue
                if entity is not None or name != symbol.name:
                    continue
                if site.path.endswith((".py", ".pyi")) != is_python:
                    continue
                if site.receiver:
                    if symbol.kind != "method":
                        continue
                    if symbol.name in _COMMON_NAMES and definitions > 1:
                        continue
                elif symbol.kind == "method" or (is_python and name in _BUILTINS):
                    continue
                out.append(Caller(site, "candidate", definitions))
        return sorted(out, key=lambda c: (c.site.path, c.site.line, c.site.receiver))

    def search(self, query: str, limit: int = 10) -> list[SearchHit]:
        words = list(dict.fromkeys(tokens(query)))[:64]
        if not words or limit <= 0:
            return []
        select = (
            "SELECT d.id, d.path, d.start, d.end, d.symbol, {score} FROM {source} "
            "JOIN manifest m ON m.commit_id = ? AND m.path = d.path AND m.blob = d.blob "
        )
        rows: list[tuple[int, str, int, int, str, float]] = []
        name = query.strip().removesuffix("()")
        # Only an identifier asks for a definition; a sentence is left to ranking.
        if re.fullmatch(r"[\w.]+", name):
            last = name.rpartition(".")[2]
            exact = self._db.execute(
                select.format(score="0.0", source="docs d") + "WHERE d.key = ?",
                (self.commit, last.lower()),
            ).fetchall()
            exact = [r for r in exact if f".{r[4]}".lower().endswith(f".{name.lower()}")]
            exact.sort(
                key=lambda r: (
                    r[4].rpartition(".")[2] != last,
                    is_test_path(r[1]),
                    r[1],
                    r[2],
                )
            )
            rows = [(*r[:5], 1000.0) for r in exact[:limit]]
        match = " OR ".join(f'"{w}"' for w in words)
        ranked = self._db.execute(
            select.format(
                score="-bm25(fts, 8.0, 3.0, 1.0) AS score",
                source="fts JOIN docs d ON d.id = fts.rowid",
            )
            + "WHERE fts MATCH ? ORDER BY score DESC, d.path, d.start LIMIT ?",
            (self.commit, match, limit + len(rows)),
        )
        seen = {r[0] for r in rows}
        rows += [r for r in ranked if r[0] not in seen]
        texts: dict[str, list[str]] = {}
        hits = []
        for _, path, start, end, symbol, score in rows[:limit]:
            if path not in texts:
                texts[path] = (self.text(path) or "").split("\n")
            body = texts[path][start - 1 : end]
            first = next(
                (i for i, line in enumerate(body) if any(w in line.lower() for w in words)), 0
            )
            snippet = "\n".join(body[first : first + 5])
            hits.append(SearchHit(path, start, end, symbol, score, snippet))
        return hits

    # ── structure ───────────────────────────────────────────────────────

    def modules(self) -> list[Module]:
        groups: dict[str, dict[str, int]] = defaultdict(dict)
        for fact in self._files.values():
            code = fact.language or posixpath.splitext(fact.path)[1] in _OTHER_CODE
            if code and not fact.is_generated:
                groups[posixpath.dirname(fact.path)][fact.path] = fact.lines
        # Deepest first, so a chain of tiny directories folds all the way up.
        pending = sorted(
            {d for g in groups for d in _ancestors(g)}, key=lambda d: (-d.count("/"), d)
        )
        for folder in pending:
            if folder and sum(groups.get(folder, {}).values()) < MODULE_MIN_LINES:
                groups[posixpath.dirname(folder)].update(groups.pop(folder, {}))
        out: list[Module] = []
        for folder in sorted(groups):
            chunks: list[list[str]] = [[]]
            size = 0
            for path, lines in sorted(groups[folder].items()):
                if chunks[-1] and size + lines > MODULE_MAX_LINES:
                    chunks.append([])
                    size = 0
                chunks[-1].append(path)
                size += lines
            for number, paths in enumerate(chunks, 1):
                if not paths:
                    continue
                name = folder or "."
                if len(chunks) > 1:
                    name = f"{name} ({number})"
                total = sum(groups[folder][p] for p in paths)
                out.append(Module(name, tuple(paths), total))
        return out

    def module_edges(self) -> list[ModuleEdge]:
        home = {path: m.name for m in self.modules() for path in m.paths}
        found: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(list)
        for fact in self._imports:
            source, target = home.get(fact.path), home.get(fact.target)
            if source and target and source != target:
                found[(source, target)].append((fact.path, fact.line))
        return [
            ModuleEdge(source, target, len(at), "{}:{}".format(*min(at)))
            for (source, target), at in sorted(found.items())
        ]

    def entry_points(self) -> list[Symbol]:
        found: dict[tuple[str, str], Symbol] = {}

        def add(path: str, qualname: str, fallback: str) -> None:
            symbol = self._symbols.get((path, qualname))
            if symbol is None:
                # A script without a named function: the file itself is the way in.
                lines = self._files[path].lines
                symbol = Symbol(path, fallback, fallback, "variable", 1, max(1, lines))
            found[(path, symbol.qualname)] = symbol

        for path, facts in self._facts.items():
            if self._files[path].is_test:
                continue
            has_main = path.endswith(".py") and (path, "main") in self._symbols
            if has_main:
                add(path, "main", "main")
            for qualname, reason in facts.marks:
                if reason == "main" and not has_main:
                    add(path, "", "__main__")
                elif reason == "react":
                    add(path, "", "<react root>")
                elif reason in ("route", "command"):
                    add(path, qualname, qualname)
        for path in self._files:
            name = posixpath.basename(path)
            if name == "pyproject.toml":
                self._project_scripts(path, add)
            elif name == "package.json":
                self._package_scripts(path, add)
        return [found[key] for key in sorted(found)]

    def _project_scripts(self, path: str, add: Any) -> None:
        try:
            data = tomllib.loads(self.text(path) or "")
            scripts = data.get("project", {}).get("scripts", {})
            for value in scripts.values():
                module, _, function = str(value).partition(":")
                target = self._modules_of.python(path, module)
                if target:
                    add(target, function, function or "__main__")
        except (ValueError, AttributeError):
            logger.warning("unreadable config %s", path)

    def _package_scripts(self, path: str, add: Any) -> None:
        try:
            data = json.loads(self.text(path) or "")
            binary = data.get("bin") or []
            values = list(binary.values()) if isinstance(binary, dict) else [binary]
            for value in [*values, data.get("main")]:
                if not isinstance(value, str):
                    continue
                target = self._modules_of.script(path, "./" + value.removeprefix("./"))
                if target:
                    add(target, "main", "<package entry>")
        except (ValueError, AttributeError):
            logger.warning("unreadable config %s", path)


def _ancestors(path: str) -> Iterator[str]:
    while path:
        yield path
        path = posixpath.dirname(path)
