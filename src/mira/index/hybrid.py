"""The file index from two readers: parsers give the structure, a model says what a file is for.

The model gets a digest of each source file instead of its text, and tests are not sent at all.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import defaultdict
from pathlib import Path
from typing import Any

from mira.index.setup import RepoSetup
from mira.index.store import FileSummary, SymbolInfo
from mira.kb.facts import FactSnapshot, FactStore, is_test_path
from mira.kb.types import Symbol

logger = logging.getLogger(__name__)

_HEAD_CHARS, _EXCERPT_CHARS = 1_200, 3_000
_MAX_DEFINITIONS, _MAX_USES = 60, 12
_BATCH_FILES, _BATCH_CHARS = 12, 30_000
_DOC_CHARS = 140


def _hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()


async def open_index(platform: str, owner: str, repo: str, setup: RepoSetup) -> HybridIndex | None:
    """Bring the code map up to date and open it; None where only the model can index.

    A failed download is raised: going on without the map would cost many times the calls.
    """
    from mira.kb import jobs
    from mira.platforms.review_jobs import _provider_factories

    if platform != "github" or platform not in _provider_factories:
        return None

    try:
        await jobs.index_code(platform, owner, repo)
    except jobs.StartRefused as exc:
        logger.warning("No code map for %s/%s, a model reads the files: %s", owner, repo, exc)
        return None
    # Loading and resolving a large repository takes seconds.
    return await asyncio.to_thread(_open, jobs.facts_path(platform, owner, repo), setup)


def _open(path: Path, setup: RepoSetup) -> HybridIndex | None:
    store = FactStore(path)
    snapshot = store.latest(setup.ref)
    if snapshot is None:
        store.close()
        return None
    return HybridIndex(store, snapshot, setup.include_tests)


class HybridIndex:
    def __init__(
        self, store: FactStore, snapshot: FactSnapshot, describe_tests: bool = False
    ) -> None:
        self._describe_tests = describe_tests
        self._store = store
        self._snapshot = snapshot
        # Both readers work on the same commit, whatever is pushed meanwhile.
        self.commit = snapshot.commit
        self._files = {f.path: f for f in snapshot.files()}
        self._imports: dict[str, list[str]] = defaultdict(list)
        for i in snapshot.imports():
            if i.target and i.target not in self._imports[i.path]:
                self._imports[i.path].append(i.target)
        self._links: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
        for site, target in snapshot.links():
            caller = site.caller.rpartition(".")[2]
            if caller and target.path != site.path:
                self._links[site.path].add((caller, target.path, target.name))

    def close(self) -> None:
        self._store.close()

    def _symbols(self, path: str, content: str) -> list[Symbol]:
        """Nothing when the index holds another version of the file."""
        text = self._snapshot.text(path)
        same = text is not None and text == content.lstrip("\ufeff").replace("\r\n", "\n")
        return self._snapshot.symbols(path) if same else []

    def structure_only(self, path: str) -> bool:
        """Generated files, and tests unless asked for, are not worth a model's reading."""
        known = self._files.get(path)
        test = is_test_path(path) and not self._describe_tests
        return test or bool(known and known.is_generated)

    def file(self, path: str, content: str, language: str) -> FileSummary:
        """The entry of a file as far as code can tell it: everything but its purpose."""
        lines = content.split("\n")
        symbols = self._symbols(path, content)
        return FileSummary(
            path=path,
            language=language,
            summary="",
            symbols=[
                SymbolInfo(s.name, s.kind, s.signature, _doc(lines, s))
                for s in symbols
                if not s.name.startswith("_")
            ],
            imports=list(self._imports.get(path, [])) if symbols else [],
            symbol_refs=sorted(self._links.get(path, ())) if symbols else [],
            content_hash=_hash(content),
            loc=content.count("\n") + (not content.endswith("\n") and bool(content)),
        )

    def digest(self, path: str, content: str) -> str:
        """What the model reads instead of the file."""
        symbols = self._symbols(path, content)
        if not symbols:
            return content[:_EXCERPT_CHARS]
        lines = content.split("\n")
        longest = sorted(symbols, key=lambda s: s.start - s.end)[:_MAX_DEFINITIONS]
        shown = []
        for s in sorted(longest, key=lambda s: s.start):
            doc = _doc(lines, s)
            shown.append(
                f"- {s.kind} {s.signature or s.qualname}"[:200] + (f": {doc}" if doc else "")
            )
        if len(symbols) > len(longest):
            shown.append(f"- and {len(symbols) - len(longest)} shorter ones")
        parts = [content[:_HEAD_CHARS], "Definitions:\n" + "\n".join(shown)]
        if uses := self._imports.get(path):
            parts.append("Uses: " + ", ".join(uses[:_MAX_USES]))
        return "\n\n".join(parts)

    def batches(self, files: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
        """Neighbouring files together, so the model sees what tells them apart."""
        out: list[list[tuple[str, str]]] = [[]]
        size = 0
        for path, content in sorted(files):
            chars = len(self.digest(path, content))
            if out[-1] and (len(out[-1]) >= _BATCH_FILES or size + chars > _BATCH_CHARS):
                out.append([])
                size = 0
            out[-1].append((path, content))
            size += chars
        return [batch for batch in out if batch]

    def merge(self, by_code: FileSummary, by_model: FileSummary) -> FileSummary:
        by_code.summary = by_model.summary
        by_code.external_refs = by_model.external_refs
        return by_code


def _doc(lines: list[str], symbol: Symbol) -> str:
    """The first line of a docstring, or of the comment right above."""
    for line in lines[symbol.start : min(symbol.start + 8, symbol.end)]:
        text = line.strip()
        if text.startswith(('"""', "'''", 'r"""')):
            return text.lstrip("r").strip("\"' ")[:_DOC_CHARS]
    above: list[str] = []
    for line in reversed(lines[max(0, symbol.start - 7) : symbol.start - 1]):
        text = line.strip()
        if not text.startswith(("//", "/*", "*", "#")):
            break
        if words := text.strip("/*# "):
            above.append(words)
    return above[-1][:_DOC_CHARS] if above else ""


def purposes(
    platform: str, owner: str, repo: str, snapshot: Any, paths: Any = None
) -> dict[str, str]:
    """What a model wrote about files whose text has not changed since."""
    from mira.index.store import IndexStore

    store = IndexStore.open(owner, repo, platform=platform)
    try:
        wanted = store.all_paths() if paths is None else paths
        found = store.get_summaries(list(wanted))
    finally:
        store.close()
    out = {}
    for path, entry in found.items():
        text = snapshot.text(path) if entry.summary else None
        if text is not None and entry.content_hash in (
            _hash(text),
            _hash(text.replace("\n", "\r\n")),
        ):
            out[path] = " ".join(entry.summary.split())
    return out
