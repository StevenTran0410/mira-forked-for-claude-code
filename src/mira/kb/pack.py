"""The code a reviewer needs around a change, so it judges instead of searching for it.

Every file an agent opens by itself stays in its context for the rest of the run, so handing
over the right hundred lines is much cheaper than letting it look for them.
"""

from __future__ import annotations

from collections.abc import Iterable

from mira.kb.impact import changed_lines, changed_symbols
from mira.kb.types import Snapshot, Symbol
from mira.models import FileDiff

MAX_CHARS = 60_000
_WHOLE, _AROUND = 160, 40
_CALLERS, _CALLER_LINES = 3, 6
_CALLED, _CALLED_LINES = 14, 40


def _numbered(lines: list[str], start: int, end: int) -> str:
    """Lines ``start`` to ``end``, counted from 1, as "12| code"."""
    start, end = max(1, start), min(len(lines), end)
    return "\n".join(f"{n}| {lines[n - 1]}" for n in range(start, end + 1))


def _ranges(points: Iterable[int], around: int, low: int, high: int) -> list[tuple[int, int]]:
    """Windows around the points, merged where they touch."""
    out: list[tuple[int, int]] = []
    for point in sorted(set(points)):
        start, end = max(low, point - around), min(high, point + around)
        if out and start <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(end, out[-1][1]))
        else:
            out.append((start, end))
    return out


class _Pack:
    def __init__(self, snapshot: Snapshot, max_chars: int) -> None:
        self.snapshot = snapshot
        self.left = max_chars
        self._lines: dict[str, list[str]] = {}
        self._shown: set[tuple[str, int]] = set()

    def lines(self, path: str) -> list[str]:
        if path not in self._lines:
            self._lines[path] = (self.snapshot.text(path) or "").splitlines()
        return self._lines[path]

    def see(self, path: str, numbers: Iterable[int]) -> None:
        """The reader has these lines already."""
        self._shown.update((path, n) for n in numbers)

    def add(self, parts: list[str], path: str, start: int, end: int, title: str) -> None:
        wanted = [(path, n) for n in range(start, end + 1)]
        if all(key in self._shown for key in wanted):
            return
        text = f"#### {path}:{start} {title}\n{_numbered(self.lines(path), start, end)}"
        if len(text) > self.left:
            return
        self.left -= len(text)
        self._shown.update(wanted)
        parts.append(text)

    def function(self, parts: list[str], symbol: Symbol, points: Iterable[int]) -> None:
        """A whole function, or the windows that matter of a very long one."""
        if symbol.end - symbol.start < _WHOLE:
            self.add(parts, symbol.path, symbol.start, symbol.end, symbol.qualname)
            return
        for start, end in _ranges([symbol.start, *points], _AROUND, symbol.start, symbol.end):
            self.add(parts, symbol.path, start, end, f"part of {symbol.qualname}")

    def callers(self, parts: list[str], symbol: Symbol, skip: set[str]) -> None:
        found = [
            c
            for c in self.snapshot.callers(symbol)
            if c.level == "exact" and c.site.path not in skip
        ]
        tests = {f.path for f in self.snapshot.files() if f.is_test} if found else set()
        found = [c for c in found if c.site.path not in tests]
        for caller in found[:_CALLERS]:
            line = caller.site.line
            title = f"{caller.site.caller or 'module level'} calls {symbol.qualname}"
            start, end = line - _CALLER_LINES, line + _CALLER_LINES
            start, end = max(1, start), min(len(self.lines(caller.site.path)), end)
            self.add(parts, caller.site.path, start, end, title)

    def called(self, parts: list[str], symbols: Iterable[Symbol]) -> None:
        for symbol in list(symbols)[:_CALLED]:
            end = min(symbol.end, symbol.start + _CALLED_LINES)
            self.add(parts, symbol.path, symbol.start, end, symbol.qualname)


def _section(title: str, parts: list[str]) -> str:
    return f"### {title}\n" + "\n\n".join(parts) if parts else ""


def around_change(snapshot: Snapshot, files: list[FileDiff], max_chars: int = MAX_CHARS) -> str:
    """Changed functions in full, who calls them and what they call."""
    pack = _Pack(snapshot, max_chars)
    touched: dict[str, list[int]] = {}
    for diff in files:
        touched[diff.path] = list(changed_lines(diff))
        for hunk in diff.hunks:
            pack.see(diff.path, range(hunk.target_start, hunk.target_start + hunk.target_length))
    symbols = [s for s in changed_symbols(snapshot, files) if s.kind != "class"]
    bodies: list[str] = []
    callers: list[str] = []
    called: list[str] = []
    for symbol in symbols:
        pack.function(bodies, symbol, touched[symbol.path])
    for symbol in symbols:
        pack.callers(callers, symbol, set(touched))
    wanted: dict[tuple[str, int], Symbol] = {}
    for symbol in symbols:
        inside = [n for n in touched[symbol.path] if symbol.start <= n <= symbol.end]
        for target in snapshot.called_by(symbol, inside):
            wanted.setdefault((target.path, target.start), target)
    pack.called(called, wanted.values())
    sections = (
        _section("Changed functions, beyond what the diff shows", bodies),
        _section("Places that call them", callers),
        _section("Functions they call", called),
    )
    return "\n\n".join(s for s in sections if s)


def around_places(
    snapshot: Snapshot, places: list[tuple[str, int]], max_chars: int = MAX_CHARS
) -> str:
    """The functions at these lines, who calls them and what they call; for checking claims."""
    pack = _Pack(snapshot, max_chars)
    bodies: list[str] = []
    around: list[str] = []
    symbols: dict[tuple[str, int], Symbol] = {}
    for path, line in places:
        symbol = snapshot.enclosing(path, line)
        if symbol is None or symbol.kind == "class":
            end = len(pack.lines(path))
            if end:
                start, stop = max(1, line - _AROUND // 2), min(end, line + _AROUND // 2)
                pack.add(bodies, path, start, stop, "around the finding")
            continue
        symbols[symbol.path, symbol.start] = symbol
        pack.function(bodies, symbol, [n for p, n in places if p == path])
    for symbol in symbols.values():
        pack.callers(around, symbol, set())
        pack.called(around, snapshot.called_by(symbol, None))
    sections = (_section("Code at the findings", bodies), _section("Callers and callees", around))
    return "\n\n".join(s for s in sections if s)
