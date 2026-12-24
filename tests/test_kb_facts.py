"""Static facts index: parsing, import resolution, callers, search and structure."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from mira.kb.facts import FactStore, tokens
from mira.kb.facts_cli import facts
from mira.kb.parse import parse_file

TREE = {
    "src/app/__init__.py": "from .core import Engine\n",
    "src/app/base.py": """
class Base:
    def ping(self):
        return 1
""",
    "src/app/core.py": """
import json

from . import util
from .base import Base
from .util import helper as aid

LIMIT_FOR_FROBNICATION = 3


class Engine(Base):
    handler = lambda self: None

    def run(self, items):
        self.ping()
        self.stop()
        aid()
        util.helper()
        items.get("x")
        json.dumps({})

        def inner():
            return 2

        return inner()

    def stop(self):
        pass


def shadow(helper):
    helper()
""",
    "src/app/util.py": """
def helper():
    return 1


def dumps(value):
    return value


def get(key):
    return key


class Other:
    def get(self):
        return 0

    def lonely_method(self):
        return 0
""",
    "src/app/main.py": """
from app import Engine
from app.util import Other

router = object()


@router.get("/health")
def health():
    Engine().run([])
    Other.get(None)
    thing.lonely_method()


def main():
    health()


if __name__ == "__main__":
    main()
""",
    "tests/test_core.py": "def test_engine():\n    pass\n",
    "web/tsconfig.json": """{
  // comment, and a "//" inside a string below
  "compilerOptions": { "baseUrl": ".", "paths": { "@/*": ["./src/*"], } },
}""",
    "web/package.json": '{"bin": "./src/cli.js"}',
    "web/src/api/index.ts": """
export function getUserById(id: string) { return id }
export const api = { fetchAll() { return [] } }
export interface User { id: string }
""",
    "web/src/Card.tsx": """
export default function Card() { return <div/> }
""",
    "web/src/main.tsx": """
import { createRoot } from 'react-dom/client'
import { getUserById as lookup, api } from '@/api'
import Card from './Card'
export * from './api/index.js'

export const App = () => {
  lookup('1')
  api.fetchAll()
  return <Card />
}

class Store {
  refresh = () => { this.load() }
  load() {}
}

createRoot(document.body).render(<App />)
""",
    "web/src/cli.js": "const { getUserById } = require('./api')\ngetUserById(1)\n",
    "web/node_modules/dep/index.js": "export function vendored() {}\n",
    "docs/distribution/notes.md": "The zyzzyva setting is documented only here.\n",
    "broken.py": "def oops(:\n    half_written_marker = 1\n",
}


def write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.lstrip("\n").encode())
    return root


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = write(tmp_path / "tree", TREE)
    (root / "blob.bin").write_bytes(b"\0\1zyzzyva")
    return root


@pytest.fixture
def store(tmp_path: Path, tree: Path):
    store = FactStore(tmp_path / "facts.db")
    store.index_tree(tree, "c1", ref="main")
    yield store
    store.close()


def callers(store: FactStore, path: str, qualname: str) -> list[tuple[str, int, str]]:
    snapshot = store.snapshot("c1")
    symbol = next(s for s in snapshot.symbols(path) if s.qualname == qualname)
    return [(c.site.path, c.site.line, c.level) for c in snapshot.callers(symbol)]


def test_symbols_and_decorators(store):
    snapshot = store.snapshot("main")
    core = {s.qualname: s.kind for s in snapshot.symbols("src/app/core.py")}
    assert core == {
        "Engine": "class",
        "Engine.handler": "method",
        "Engine.run": "method",
        "Engine.run.inner": "function",
        "Engine.stop": "method",
        "shadow": "function",
    }
    health = snapshot.symbols("src/app/main.py", "health")[0]
    assert snapshot.text("src/app/main.py").split("\n")[health.start - 1].startswith("@router")
    web = {s.qualname for s in snapshot.symbols("web/src/main.tsx")}
    assert {"App", "Store", "Store.refresh", "Store.load"} <= web
    api = {s.qualname for s in snapshot.symbols("web/src/api/index.ts")}
    assert {"getUserById", "api", "api.fetchAll", "User"} <= api


def test_files_skipped_and_flagged(store):
    snapshot = store.snapshot("c1")
    files = {f.path: f for f in snapshot.files()}
    assert "web/node_modules/dep/index.js" not in files and "blob.bin" not in files
    assert "docs/distribution/notes.md" in files  # "dist" is matched as a whole segment only
    assert files["tests/test_core.py"].is_test
    assert not files["broken.py"].parsed
    assert snapshot.search("half_written_marker")[0].path == "broken.py"


def test_imports_resolved(store):
    snapshot = store.snapshot("c1")
    targets = {(i.path, i.module, i.target) for i in snapshot.imports()}
    core = "src/app/core.py"
    assert (core, ".", "src/app/util.py") in targets
    assert (core, ".base", "src/app/base.py") in targets
    assert (core, "json", "") in targets
    assert ("src/app/main.py", "app.util", "src/app/util.py") in targets
    main = "web/src/main.tsx"
    assert (main, "@/api", "web/src/api/index.ts") in targets
    assert (main, "./Card", "web/src/Card.tsx") in targets
    assert (main, "./api/index.js", "web/src/api/index.ts") in targets
    assert {i.path for i in snapshot.importers("src/app/base.py")} == {core}


def test_callers_levels(store):
    core, util, main = "src/app/core.py", "src/app/util.py", "src/app/main.py"
    assert callers(store, "src/app/base.py", "Base.ping") == [(core, 14, "exact")]
    assert callers(store, core, "Engine.stop") == [(core, 15, "exact")]
    assert callers(store, core, "Engine.run.inner") == [(core, 24, "exact")]
    assert callers(store, core, "Engine") == [(main, 9, "exact")]
    # Aliased import and module.attr are exact; a parameter of the same name is not.
    assert callers(store, util, "helper") == [
        (core, 16, "exact"),
        (core, 17, "exact"),
        (core, 31, "candidate"),
    ]
    # A dict-like .get on an unknown receiver is dropped, an imported class is not.
    assert callers(store, util, "get") == []
    assert callers(store, util, "Other.get") == [(main, 10, "exact")]
    assert callers(store, util, "Other.lonely_method") == [(main, 11, "candidate")]
    # json.dumps belongs to the standard library, not to the local function.
    assert callers(store, util, "dumps") == []


def test_callers_typescript(store):
    api, main = "web/src/api/index.ts", "web/src/main.tsx"
    assert callers(store, api, "getUserById") == [
        ("web/src/cli.js", 2, "exact"),
        (main, 7, "exact"),
    ]
    assert callers(store, api, "api.fetchAll") == [(main, 8, "exact")]
    assert callers(store, "web/src/Card.tsx", "Card") == [(main, 9, "exact")]
    assert callers(store, main, "Store.load") == [(main, 13, "exact")]


def test_search(store):
    snapshot = store.snapshot("c1")
    assert tokens("getUserById2 HTTPServer") == [
        "getuserbyid2", "get", "user", "by", "id", "2", "httpserver", "http", "server",
    ]  # fmt: skip
    assert snapshot.search("getUserById")[0].symbol == "getUserById"
    assert snapshot.search("user by id")[0].symbol == "getUserById"
    assert snapshot.search("Other.get")[0].symbol == "Other.get"
    # Words seen once, outside any symbol, are still found.
    assert snapshot.search("zyzzyva")[0].path == "docs/distribution/notes.md"
    assert snapshot.search("frobnication")[0].path == "src/app/core.py"
    for hostile in ('"', "a AND (", "NEAR(x y)", "col:val*", "-", "", "   "):
        snapshot.search(hostile)
    assert snapshot.search("zyzzyva", limit=0) == []


def test_every_line_is_searchable(store):
    snapshot = store.snapshot("c1")
    for path in ("src/app/core.py", "web/src/main.tsx"):
        text = snapshot.text(path).split("\n")
        for number, line in enumerate(text, 1):
            for word in tokens(line)[:1]:
                hits = snapshot.search(word, limit=100)
                assert any(h.path == path and h.start <= number <= h.end for h in hits), line


def test_structure(store):
    snapshot = store.snapshot("c1")
    entries = {(s.path, s.qualname) for s in snapshot.entry_points()}
    assert {
        ("src/app/main.py", "health"),
        ("src/app/main.py", "main"),
        ("web/src/main.tsx", "<react root>"),
        ("web/src/cli.js", "<package entry>"),
    } <= entries
    assert snapshot.enclosing("src/app/core.py", 22).qualname == "Engine.run.inner"
    assert [m.name for m in snapshot.modules()] == ["."]  # everything here is tiny


def test_modules_split_and_edges(tmp_path):
    big = "".join(f"def f{i}():\n    pass\n" for i in range(1500))
    root = write(
        tmp_path / "tree",
        {
            "a/one.py": big,
            "a/two.py": big,
            "b/use.py": "from a.one import f1\n" + big[:8000],
        },
    )
    store = FactStore(tmp_path / "facts.db")
    store.index_tree(root, "c1")
    snapshot = store.snapshot("c1")
    assert [m.name for m in snapshot.modules()] == ["a (1)", "a (2)", "b"]
    assert [(e.source, e.target, e.count, e.example) for e in snapshot.module_edges()] == [
        ("b", "a (1)", 1, "b/use.py:1")
    ]
    store.close()


def test_blobs_shared_between_commits(store, tree):
    write(tree, {"src/app/base.py": "class Base:\n    def pong(self):\n        return 1\n"})
    stats = store.index_tree(tree, "c2")
    assert stats.parsed == 1 and stats.reused > 5
    assert store.latest().commit == "c1", "a pull request head is not the state of the branch"
    store.index_tree(tree, "c2", "main")
    assert stats.failed == ["broken.py"]
    assert store.index_tree(tree, "c2").parsed == 0
    assert store.latest().commit == "c2"
    store.index_tree(tree, "c3", "other")
    assert (store.latest().commit, store.latest("main").commit) == ("c3", "c2")
    assert store.snapshot("c1").symbols("src/app/base.py", "ping")
    assert not store.snapshot("c2").symbols(name="ping")
    assert not store.snapshot("c2").search("ping")[:1][0].path.endswith("base.py")
    with pytest.raises(KeyError):
        store.snapshot("nope")


def test_unchanged_file_moved_keeps_parse(store, tree):
    (tree / "src/app/util.py").rename(tree / "src/app/tools.py")
    stats = store.index_tree(tree, "c2")
    assert stats.parsed == 0
    assert store.snapshot("c2").symbols("src/app/tools.py", "helper")[0].path == "src/app/tools.py"


def test_deterministic(tmp_path, tree):
    def dump(name: str) -> str:
        store = FactStore(tmp_path / name)
        store.index_tree(tree, "")
        snapshot = store.latest()
        out = [
            snapshot.commit,
            snapshot.imports(),
            snapshot.modules(),
            snapshot.module_edges(),
            snapshot.entry_points(),
            snapshot.search("engine run helper"),
            [snapshot.callers(s) for s in snapshot.symbols()],
        ]
        store.close()
        return repr(out)

    assert dump("one.db") == dump("two.db")


def test_parser_never_raises():
    deep = ("x = " + "[" * 5000 + "]" * 5000).encode()
    for language in ("python", "typescript", "tsx", "javascript"):
        parse_file("x", deep, language)
        parse_file("x", b"\xff\xfe class {{{ def (", language)


def test_self_referencing_base(tmp_path):
    root = write(tmp_path / "tree", {"a.py": "class A(A.B):\n    def f(self):\n        self.g()\n"})
    store = FactStore(tmp_path / "facts.db")
    store.index_tree(root, "c1")
    snapshot = store.latest()
    assert snapshot.callers(snapshot.symbols("a.py", "f")[0]) == []
    store.close()


def test_cli(tmp_path, tree):
    db = str(tmp_path / "cli.db")
    runner = CliRunner()
    assert "files" in runner.invoke(facts, ["index", str(tree), "--db", db]).output
    assert "getUserById" in runner.invoke(facts, ["search", "getUserById", "--db", db]).output
    assert "[exact]" in runner.invoke(facts, ["callers", "getUserById", "--db", db]).output
    assert "entry points:" in runner.invoke(facts, ["map", "--db", db]).output
    missing = runner.invoke(facts, ["map", "--db", str(tmp_path / "none.db")])
    assert missing.exit_code == 1 and "no index" in missing.output
