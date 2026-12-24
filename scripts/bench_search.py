"""Offline benchmark of the facts index: search recall, index cost and call resolution.

    python scripts/bench_search.py DIR [DIR ...]
    python scripts/bench_search.py DIR --old-db other.db --old-snapshot ID --old-prefix src/

Queries are the names defined exactly once outside tests; the expected answer is the
defining file. No model and no network.
"""

from __future__ import annotations

import argparse
import sqlite3
import tempfile
from collections import Counter
from pathlib import Path

from mira.kb.facts import FactSnapshot, FactStore, tokens

_KS = (1, 5, 10)


def unique_names(snapshot: FactSnapshot) -> list[tuple[str, str]]:
    """(name, defining file) of every function or class defined once outside tests."""
    tests = {f.path for f in snapshot.files() if f.is_test}
    symbols = [s for s in snapshot.symbols() if s.path not in tests]
    count = Counter(s.name for s in symbols)
    return sorted(
        (s.name, s.path)
        for s in symbols
        if count[s.name] == 1
        and s.kind in ("function", "method", "class")
        and not s.name.startswith("__")
    )


def as_words(name: str) -> str:
    # The first token is the whole identifier; keep only the parts.
    parts = tokens(name)
    return " ".join(parts[1:] if len(parts) > 1 else parts)


def recall(snapshot: FactSnapshot, queries: list[tuple[str, str]]) -> dict[int, float]:
    found = dict.fromkeys(_KS, 0)
    for query, path in queries:
        ranked = list(dict.fromkeys(h.path for h in snapshot.search(query, max(_KS))))
        for k in _KS:
            found[k] += path in ranked[:k]
    return {k: n / max(1, len(queries)) for k, n in found.items()}


def exact_edges(snapshot: FactSnapshot) -> tuple[set[tuple[str, str]], Counter[str]]:
    edges: set[tuple[str, str]] = set()
    sites: Counter[str] = Counter()
    for symbol in snapshot.symbols():
        for caller in snapshot.callers(symbol):
            sites[caller.level] += 1
            if caller.level == "exact":
                site = caller.site
                edges.add((f"{site.path}::{site.caller}", f"{symbol.path}::{symbol.qualname}"))
    return edges, sites


def compare(snapshot: FactSnapshot, db: str, snapshot_id: str, prefix: str) -> None:
    """Exact edges against the `symbol_graph_edges` table of another indexer."""
    known = {f"{s.path}::{s.qualname}" for s in snapshot.symbols()}
    old_db = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True)
    rows = old_db.execute(
        "SELECT src_symbol, dst_symbol FROM symbol_graph_edges "
        "WHERE snapshot_id = ? AND edge_type IN ('calls', 'instantiates')",
        (snapshot_id,),
    )
    old = {
        (src.removeprefix(prefix), dst.removeprefix(prefix))
        for src, dst in rows
        if src.startswith(prefix) and dst.startswith(prefix)
    }
    old_db.close()
    # Only edges between symbols both indexes can name are comparable.
    old = {e for e in old if e[0] in known and e[1] in known}
    new = {e for e in exact_edges(snapshot)[0] if e[0] in known}
    print(f"edges old={len(old)} new={len(new)} both={len(old & new)}")
    for label, only in (("only old", old - new), ("only new", new - old)):
        print(f"  {label}: {len(only)}")
        for src, dst in sorted(only)[:: max(1, len(only) // 10)][:10]:
            print(f"    {src} -> {dst}")


def run(root: Path, args: argparse.Namespace) -> None:
    with tempfile.TemporaryDirectory() as folder:
        db = Path(folder, "facts.db")
        store = FactStore(db)
        first = store.index_tree(root, "bench")
        second = store.index_tree(root, "bench")
        snapshot = store.snapshot("bench")
        print(f"== {root.name}")
        print(
            f"files={first.files} symbols={first.symbols} failed={len(first.failed)} "
            f"index={first.seconds:.1f}s reindex={second.seconds:.2f}s "
            f"size={db.stat().st_size / 1e6:.1f}MB"
        )
        exact = unique_names(snapshot)
        words = [(as_words(name), path) for name, path in exact]
        for label, queries in (("name", exact), ("words", words)):
            scores = recall(snapshot, queries)
            line = " ".join(f"r@{k}={v:.3f}" for k, v in scores.items())
            print(f"{label:5} n={len(queries)} {line}")
        _, sites = exact_edges(snapshot)
        print(f"caller rows: {dict(sorted(sites.items()))}")
        if args.old_db:
            compare(snapshot, args.old_db, args.old_snapshot, args.old_prefix)
        store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("dirs", nargs="+", type=Path)
    parser.add_argument("--old-db", default="")
    parser.add_argument("--old-snapshot", default="")
    parser.add_argument("--old-prefix", default="", help="Path prefix of DIR inside the old index.")
    args = parser.parse_args()
    for root in args.dirs:
        run(root.resolve(), args)


if __name__ == "__main__":
    main()
