"""The repo page and blast badge must not query once per file or symbol."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mira.dashboard import api
from mira.dashboard.routers import repos
from mira.index.store import ExternalRef, FileSummary, IndexStore, SymbolInfo

_FILES = 3000
_SYMBOLS_PER_FILE = 5
_REFS_PER_FILE = 10


def _populate(store: IndexStore) -> None:
    conn = store._conn
    paths = [f"src/m{n}.py" for n in range(_FILES)]
    with conn:
        conn.executemany("INSERT INTO files (path, summary) VALUES (?, 's')", [(p,) for p in paths])
        conn.executemany(
            "INSERT INTO symbols (file_path, name) VALUES (?, ?)",
            [(p, f"f{s}") for p in paths for s in range(_SYMBOLS_PER_FILE)],
        )
        conn.executemany(
            "INSERT INTO symbol_refs VALUES (?, ?, ?, ?)",
            [
                (p, f"f{r % 5}", paths[(n + r + 1) % _FILES], f"f{r % 5}")
                for n, p in enumerate(paths)
                for r in range(_REFS_PER_FILE)
            ],
        )
        conn.executemany(
            "INSERT INTO external_refs (file_path, kind, target) VALUES (?, 'url', 'other')",
            [(p,) for p in paths],
        )


@pytest.fixture
def statements(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", "")
    store = IndexStore.open("example", "repo")
    _populate(store)
    store.close()

    record = SimpleNamespace(
        platform="github",
        private=False,
        last_indexed_at=0,
        status="ready",
        error="",
        base_branch_policy="",
    )
    app_db = Mock()
    app_db.get_repo_any_platform.return_value = [record]
    monkeypatch.setattr(api, "_app_db", app_db)
    monkeypatch.setattr(repos, "_pick_platform_record", lambda records: records[0])
    monkeypatch.setattr(api, "_pick_platform_record", lambda records: records[0])

    seen: list[str] = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(seen.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    return seen


def _bounded(seen: list[str]) -> None:
    # Opening a store runs its schema script; nothing else may grow with the repo.
    assert len(seen) < 150, len(seen)


def test_repo_detail(statements):
    detail = repos.get_repo_detail("example", "repo")
    assert detail.symbols_count == _FILES * _SYMBOLS_PER_FILE
    assert detail.external_refs_count == _FILES
    _bounded(statements)


def test_blast_radius_panel(statements):
    result = repos.get_blast_radius("example", "repo")
    assert len(result.internal) == _FILES
    _bounded(statements)


def test_blast_badge(statements):
    request = SimpleNamespace(state=SimpleNamespace(user=None))
    assert repos.get_blast_radius_svg("example", "repo", request).body
    _bounded(statements)


def test_existing_database_gets_the_target_index(tmp_path):
    path = str(tmp_path / "old.db")
    IndexStore(path).close()
    conn = sqlite3.connect(path)
    conn.execute("DROP INDEX idx_symbol_refs_target")
    conn.commit()
    conn.close()

    store = IndexStore(path)
    plan = store._conn.execute(
        "EXPLAIN QUERY PLAN SELECT source_path FROM symbol_refs "
        "WHERE target_path = 'a' AND target_symbol = 'b'"
    ).fetchall()
    store.close()
    assert "idx_symbol_refs_target" in str(plan)


def test_bulk_summaries_match_single_loads(tmp_path):
    store = IndexStore(str(tmp_path / "i.db"))
    store.upsert_summary(
        FileSummary(
            "a.py",
            "python",
            "a",
            symbols=[SymbolInfo("f", "function", "def f()", "d")],
            imports=["b.py"],
            symbol_refs=[("f", "b.py", "g")],
            external_refs=[ExternalRef("a.py", "url", "x", "y")],
        )
    )
    store.upsert_summary(FileSummary("b.py", "python", "b"))
    paths = ["b.py", "missing.py", "a.py"]
    assert store.get_summaries(paths) == {p: store.get_summary(p) for p in ("b.py", "a.py")}
    assert store.get_all_external_refs() == store.get_external_refs_for_paths(["a.py"])
    store.close()
