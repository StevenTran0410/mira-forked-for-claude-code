"""The product's knowledge at the head of one pull request, as a review needs it."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from typing import Any

from mira.kb.check import find_quote
from mira.kb.dossier import collect
from mira.kb.impact import changed_lines, changed_symbols, impact, open_snapshot
from mira.kb.pack import around_change, around_places
from mira.kb.types import Snapshot
from mira.ledger import Ledger
from mira.models import FileDiff, PRInfo, ReviewComment

logger = logging.getLogger(__name__)

_MAX_RECHECKS = 20
# "path:line" as findings name other places.
_PLACE = re.compile(r"([\w./-]+\.\w+):(\d+)")
# Path, line, quoted code and text of a finding.
Claim = tuple[str, int, str, str]


class ForReview:
    def __init__(self, db: Any, pr: PRInfo, snapshot: Snapshot | None) -> None:
        self.pr = pr
        self.snapshot = snapshot
        self._db = db
        self._ledger = Ledger(db, pr.platform, pr.owner, pr.repo)

    @classmethod
    async def open(cls, checkout: Any, pr: PRInfo, *, index: bool) -> ForReview:
        from mira.dashboard.api import _app_db

        snapshot = None
        if index:
            try:
                snapshot = await asyncio.to_thread(
                    open_snapshot, checkout, pr.platform, pr.owner, pr.repo, pr.head_sha
                )
            except Exception as exc:
                # The reviewer can still search by itself.
                logger.warning("No static index for this review: %s", exc)
        return cls(_app_db, pr, snapshot)

    def _collect(self, files: list[FileDiff]) -> Any:
        pr = self.pr
        paths = {f.path for f in files}
        return collect(
            self._db,
            pr.platform,
            pr.owner,
            pr.repo,
            self.snapshot,
            paths,
            pr=pr.number,
            changed={(f.path, line) for f in files for line in changed_lines(f)},
        )

    async def context(self, files: list[FileDiff]) -> tuple[str, str]:
        """Where the changed code is used, and what is already known about it."""
        try:
            used = await asyncio.to_thread(impact, self.snapshot, files) if self.snapshot else ""
            return used, (await asyncio.to_thread(self._collect, files)).text()
        except Exception as exc:
            logger.warning("No context from the index for this review: %s", exc)
            return "", ""

    def functions(self, files: list[FileDiff]) -> list[str]:
        """What the change adds or modifies, as "path:line name"; [] without an index."""
        if self.snapshot is None:
            return []
        symbols = changed_symbols(self.snapshot, files)
        return [f"{s.path}:{s.start} {s.qualname}" for s in symbols if s.kind != "class"]

    def code(self, files: list[FileDiff]) -> str:
        """The changed functions, who calls them and what they call; "" without an index."""
        return self._pack(lambda snapshot: around_change(snapshot, files))

    def evidence(self, claims: list[Claim]) -> str:
        """The code at the claims and at the places their text names."""

        def collect_places(snapshot: Snapshot) -> str:
            places = []
            for path, line, quote, body in claims:
                found = find_quote(snapshot.text(path) or "", quote, line) if quote else None
                places.append((path, found[0] if found else line))
                places += [(p, int(n)) for p, n in _PLACE.findall(body) if snapshot.text(p)]
            return around_places(snapshot, places)

        return self._pack(collect_places)

    def _pack(self, build: Callable[[Snapshot], str]) -> str:
        if self.snapshot is None:
            return ""
        try:
            return build(self.snapshot)
        except Exception as exc:
            # The reviewer can still look things up by itself.
            logger.warning("No code from the index for this review: %s", exc)
            return ""

    def outdated(self, files: list[FileDiff]) -> list[dict[str, Any]]:
        """Wiki statements whose source is gone at this head."""
        try:
            found = self._collect(files).outdated
        except Exception as exc:
            logger.warning("Could not compare the wiki with this change: %s", exc)
            return []
        return [{k: s[k] for k in ("page", "slug", "text", "path")} for s in found]

    def to_recheck(self, files: list[FileDiff]) -> list[dict[str, Any]]:
        """Open findings this push may have repaired."""
        paths = {f.path for f in files}
        # Code of another open pull request is missing here, which is not a repair.
        rows = {r["id"]: r for r in self._ledger.landed() if r["path"] in paths}
        rows |= {r["id"]: r for r in self._ledger.open(pr=self.pr.number)}
        todo = [
            r
            for r in rows.values()
            if r["last_sha"] != self.pr.head_sha and r["repaired_in"] != self.pr.number
        ]
        return sorted(todo, key=lambda r: -r["updated_at"])[:_MAX_RECHECKS]

    def turned_down(self, comment: ReviewComment) -> str:
        return self._ledger.turned_down(comment.path, comment.title, comment.existing_code)
