"""The shared "usage limit reached" pause, kept in the app settings."""

from __future__ import annotations

import json
import logging
import time
from typing import Any, NamedTuple

from mira.exceptions import UsageLimitError

logger = logging.getLogger(__name__)

_KEY = "claude_pause"


class Pause(NamedTuple):
    until: float
    message: str


# Only used while the database cannot be read or written.
_memory: Pause | None = None


def _db() -> Any:
    try:
        from mira.dashboard.api import _app_db

        return _app_db
    except Exception as exc:  # noqa: BLE001 - CLI use and tests have no database
        logger.debug("Claude pause kept in memory: %s", type(exc).__name__)
        return None


def _stored() -> Pause | None:
    db = _db()
    if db is None:
        return None
    try:
        raw = db.get_setting(_KEY)
        data = json.loads(raw) if raw else None
        return Pause(float(data["until"]), str(data["message"])) if data else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read the Claude pause: %s", type(exc).__name__)
        return None


def _store(value: str) -> bool:
    db = _db()
    if db is None:
        return False
    try:
        db.set_setting(_KEY, value)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not save the Claude pause: %s", type(exc).__name__)
        return False


def get_pause() -> Pause | None:
    """The pause in force now, if any."""
    candidates = [p for p in (_stored(), _memory) if p and p.until > time.time()]
    return max(candidates, default=None)


def set_pause(until: float, message: str) -> None:
    """Pause until ``until``; an earlier time never shortens a running pause."""
    global _memory
    current = get_pause()
    if current and current.until >= until:
        return
    saved = _store(json.dumps({"until": until, "message": message}))
    _memory = None if saved else Pause(until, message)


def clear_pause() -> None:
    global _memory
    _memory = None
    _store("")


def raise_if_paused() -> None:
    if pause := get_pause():
        raise UsageLimitError(resets_at=pause.until, message=pause.message)


def raise_if_usage_limited(*llms: Any) -> None:
    """Call before posting or publishing: callers upstream may have swallowed the error."""
    for llm in llms:
        error = getattr(llm, "usage_limit", None)
        if isinstance(error, UsageLimitError):
            raise error
