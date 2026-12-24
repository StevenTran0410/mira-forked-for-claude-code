"""Split a large change into parts a reviewer can hold in mind, keeping related files together."""

from __future__ import annotations

from collections import Counter

from mira.kb.facts import is_test_file
from mira.kb.types import Snapshot
from mira.models import FileDiff, ReviewChunk

# One very large diff got few findings: attention is the limit, not the context window.
MAX_CHARS = 120_000
# The second reader follows every function by itself, so it gets less at a time.
SECOND_LOOK_CHARS = 40_000
_NOT_CODE = frozenset(
    [
        "asciidoc",
        "css",
        "csv",
        "dotenv",
        "html",
        "ini",
        "json",
        "less",
        "markdown",
        "rst",
        "scss",
        "svg",
        "tex",
        "toml",
        "xml",
        "yaml",
    ]
)


def _size(diff: FileDiff) -> int:
    return sum(len(h.content) for h in diff.hunks) + len(diff.path)


def _links(files: list[FileDiff], snapshot: Snapshot | None) -> Counter[tuple[str, str]]:
    """How strongly two changed files belong together."""
    paths = {f.path for f in files}
    links: Counter[tuple[str, str]] = Counter()

    def link(a: str, b: str, weight: int) -> None:
        links[a, b] += weight
        links[b, a] += weight

    if snapshot is not None:
        for fact in snapshot.imports():
            if fact.path in paths and fact.target in paths and fact.path != fact.target:
                link(fact.path, fact.target, 10)
    ordered = sorted(paths)
    for i, a in enumerate(ordered):
        for b in ordered[i + 1 :]:
            if a.rpartition("/")[0] == b.rpartition("/")[0]:
                link(a, b, 1)
    return links


def related_batches(
    files: list[FileDiff], snapshot: Snapshot | None, max_chars: int = MAX_CHARS
) -> list[ReviewChunk]:
    """Every file is in exactly one batch and none is cut; a large file may fill one alone."""
    links = _links(files, snapshot)
    left = {f.path: f for f in files}
    batches: list[ReviewChunk] = []
    while left:
        seed = max(left.values(), key=lambda f: (_size(f), f.path))
        batch, used = [left.pop(seed.path)], _size(seed)
        while left:
            fitting = [f for f in left.values() if used + _size(f) <= max_chars]
            if not fitting:
                break

            def pull(f: FileDiff, inside: list[FileDiff] = batch) -> tuple[int, str]:
                return sum(links[f.path, b.path] for b in inside), f.path

            best = max(fitting, key=pull)
            if not pull(best)[0] and used > max_chars // 2:
                break
            batch.append(left.pop(best.path))
            used += _size(best)
        batches.append(ReviewChunk(files=batch, token_estimate=used // 4))
    return batches


def second_look_batches(
    files: list[FileDiff], snapshot: Snapshot | None, min_lines: int = 30
) -> list[ReviewChunk]:
    """Code without test files; nothing for a small change."""
    code = [
        f for f in files if f.language and f.language not in _NOT_CODE and not is_test_file(f.path)
    ]
    if sum(f.total_changes for f in code) < min_lines:
        return []
    return related_batches(code, snapshot, SECOND_LOOK_CHARS)
