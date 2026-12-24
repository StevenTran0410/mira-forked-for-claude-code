"""What a change reaches outside its own files, as short pointers for a reviewer."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from typing import Any

from mira.kb.types import Caller, Snapshot, Symbol
from mira.models import FileDiff

# Pointers, not code: the reviewer opens what matters with its own tools.
MAX_CHARS = 9000
_CALLERS = 5


def changed_lines(diff: FileDiff) -> Iterator[int]:
    """New-side lines that were added, or that stand where something was removed."""
    for hunk in diff.hunks:
        line = hunk.target_start
        for text in hunk.content.splitlines():
            if header := re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", text):
                line = int(header.group(1))
            elif text.startswith("+"):
                yield line
                line += 1
            elif text.startswith("-"):
                yield line
            elif not text.startswith("\\"):
                line += 1


def changed_symbols(snapshot: Snapshot, files: Iterable[FileDiff]) -> list[Symbol]:
    found: dict[tuple[str, str], Symbol] = {}
    for diff in files:
        for line in changed_lines(diff):
            if symbol := snapshot.enclosing(diff.path, line):
                found.setdefault((symbol.path, symbol.qualname), symbol)
    return list(found.values())


_DEFINITION = re.compile(
    r"^-\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:def|class|function\*?|interface)\s+(\w+)"
)


def _removed_names(snapshot: Snapshot, files: Iterable[FileDiff]) -> dict[str, str]:
    """Definitions the diff took away and nothing in the repository defines any more."""
    gone = {}
    for diff in files:
        for hunk in diff.hunks:
            for text in hunk.content.splitlines():
                if (found := _DEFINITION.match(text)) and not snapshot.symbols(name=found[1]):
                    gone[found[1]] = diff.path
    return gone


def _leftovers(snapshot: Snapshot, files: list[FileDiff]) -> list[str]:
    lines = []
    for name, path in _removed_names(snapshot, files).items():
        uses = {(c.path, c.line) for c in snapshot.calls() if c.name == name}
        uses |= {(i.path, i.line) for i in snapshot.imports() if name in i.names}
        if uses:
            where = ", ".join(f"{p}:{n}" for p, n in sorted(uses)[:_CALLERS])
            lines.append(f"- `{name}` was removed from {path}, but its name is still used: {where}")
    return lines


def _where(caller: Caller) -> str:
    return f"{caller.site.path}:{caller.site.line} in {caller.site.caller or 'module level'}"


def impact(snapshot: Snapshot, files: list[FileDiff], max_chars: int = MAX_CHARS) -> str:
    """Callers outside the change and tests of the changed files; "" when there is nothing."""
    changed = {f.path for f in files}
    tests = {f.path for f in snapshot.files() if f.is_test}
    lines = _leftovers(snapshot, files)
    touched = {(d.path, n) for d in files for n in changed_lines(d)}
    for symbol in changed_symbols(snapshot, files):
        outside = [c for c in snapshot.callers(symbol) if c.site.path not in changed]
        if not outside:
            continue
        outside.sort(key=lambda c: (c.level != "exact", c.site.path in tests, c.site.path))
        head = f"- `{symbol.qualname}` ({symbol.path}:{symbol.start})"
        if (symbol.path, symbol.start) in touched:
            head += ", its first line changed,"
        lines.append(f"{head} is used in:")
        for caller in outside[:_CALLERS]:
            sure = "" if caller.level == "exact" else " (matched by name only, may be another one)"
            lines.append(f"  - {_where(caller)}{sure}")
        if len(outside) > _CALLERS:
            lines.append(f"  - and {len(outside) - _CALLERS} more")
    for path in sorted(changed):
        using = sorted({i.path for i in snapshot.importers(path)} & tests - changed)
        if using:
            lines.append(f"- tests importing {path}: {', '.join(using[:_CALLERS])}")

    kept, size = [], 0
    for line in lines:
        size += len(line) + 1
        if size > max_chars:
            kept.append("- (list cut here)")
            break
        kept.append(line)
    return "\n".join(kept)


def open_snapshot(checkout: Any, platform: str, owner: str, repo: str, commit: str) -> Any:
    """Index an unpacked commit; unchanged files come from the cache."""
    from mira.kb.facts import FactStore
    from mira.kb.jobs import facts_path

    store = FactStore(facts_path(platform, owner, repo))
    store.index_tree(checkout.path, commit)
    return store.snapshot(commit)
