"""Books and audits in the app database, and the paid steps they were built from."""

from __future__ import annotations

import json
import time
from typing import Any, Literal

from pydantic import BaseModel

Kind = Literal["book", "audit"]
Row = dict[str, Any]
Rows = list[Row]
_COLUMNS = ("id", "kind", "platform", "owner", "repo", "commit", "created_at")
_SELECT = "SELECT id, kind, platform, owner, repo, commit_sha, created_at"


class KnowledgeStore:
    def __init__(self, db: Any = None) -> None:
        if db is None:
            from mira.dashboard.api import _app_db as db  # opened by the dashboard module
        self._db = db

    def save(
        self, kind: Kind, platform: str, owner: str, repo: str, commit: str, body: BaseModel
    ) -> int:
        return self._db.insert_knowledge(
            (kind, platform, owner, repo, commit, time.time(), body.model_dump_json())
        )

    def _one(self, where: str, params: tuple) -> dict[str, Any] | None:
        rows = self._db._job_rows(f"{_SELECT}, body FROM knowledge {where}", params)
        if not rows:
            return None
        *head, body = rows[0]
        return {**dict(zip(_COLUMNS, head, strict=True)), "body": json.loads(body)}

    def get(self, knowledge_id: int) -> dict[str, Any] | None:
        return self._one("WHERE id = ?", (knowledge_id,))

    def latest(self, kind: Kind, platform: str, owner: str, repo: str) -> dict[str, Any] | None:
        return self._one(
            "WHERE kind = ? AND platform = ? AND owner = ? AND repo = ? ORDER BY id DESC LIMIT 1",
            (kind, platform, owner, repo),
        )

    def list(self, kind: Kind) -> Rows:
        """Newest first, without the bodies."""
        rows = self._db._job_rows(
            f"{_SELECT} FROM knowledge WHERE kind = ? ORDER BY id DESC", (kind,)
        )
        return [dict(zip(_COLUMNS, row, strict=True)) for row in rows]

    def get_step(self, key: str) -> dict[str, Any] | None:
        rows = self._db._job_rows("SELECT output FROM knowledge_steps WHERE key = ?", (key,))
        return json.loads(rows[0][0]) if rows else None

    def save_step(self, key: str, output: dict[str, Any], cost_usd: float) -> None:
        self._db._write(
            "INSERT INTO knowledge_steps (key, output, cost_usd, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET output = excluded.output",
            (key, json.dumps(output), cost_usd, time.time()),
        )
