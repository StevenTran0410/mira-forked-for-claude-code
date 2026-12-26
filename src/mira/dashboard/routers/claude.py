"""Dashboard Claude Code routes: settings, runner status and the usage-limit pause."""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any, get_args

from fastapi import HTTPException, Request
from pydantic import ValidationError

from mira.claude_code.client import get_runner
from mira.claude_code.errors import claude_error
from mira.claude_code.pause import clear_pause, get_pause
from mira.claude_code.settings import (
    ClaudeSettings,
    claude_config,
    load_settings,
    on_models_page,
    save_settings,
)
from mira.claude_code.types import RunnerStatus
from mira.config import MiraConfig, load_config
from mira.dashboard import api as _api
from mira.dashboard.api import _require_admin, router
from mira.dashboard.db import redact
from mira.dashboard.model_catalog import active_backend
from mira.exceptions import LLMError
from mira.llm.claude_cli import claude_model

LEGAL_URL = "https://code.claude.com/docs/en/legal-and-compliance"
MODEL_ALIASES = ["sonnet", "opus", "haiku"]
EFFORT_VALUES = list(get_args(get_args(ClaudeSettings.model_fields["effort"].annotation)[0]))

# Pydantic's text for these is a regular expression.
_FIELD_MESSAGES = {"account": "Not a GitHub user name"}

_STATUS_TTL = 30.0
_STATUS_TIMEOUT = 10.0
# (expires, runner settings, status): every dashboard view asks, and each probe starts a process.
_status_cache: tuple[float, str, RunnerStatus] | None = None


def _defaults(config: MiraConfig) -> dict[str, Any]:
    claude = config.claude
    return {
        "engine": config.review.engine,
        "account": claude.account,
        "review_model": claude.review_model,
        "verify_model": claude.verify_model,
        "effort": claude.effort,
        "report_small": claude.report_small,
        "review_max_turns": claude.review_max_turns,
        "timeout_seconds": claude.timeout_seconds,
        "local_only": config.local_only,
        "polling_enabled": config.polling.enabled,
        "polling_interval_seconds": config.polling.interval_seconds,
    }


def _settings_response() -> dict[str, Any]:
    config = load_config()
    stored = load_settings().model_dump()
    defaults = _defaults(config)
    effective = {k: defaults[k] if v is None else v for k, v in stored.items()}
    effective["local_only"] = config.local_only or bool(stored["local_only"])
    return {
        "stored": stored,
        "defaults": defaults,
        "effective": effective,
        "source": {k: "config" if v is None else "dashboard" for k, v in stored.items()},
        "facts": {
            "auth_mode": config.claude.auth_mode,
            "runner": "remote" if config.claude.runner_url else "local",
            "concurrency": config.claude.concurrency,
            "model_aliases": MODEL_ALIASES,
            "effort_values": EFFORT_VALUES,
            "legal_url": LEGAL_URL,
            "llm_backend": active_backend(config.llm),
            "github_app": bool(
                os.environ.get("MIRA_GITHUB_APP_ID") and os.environ.get("MIRA_GITHUB_PRIVATE_KEY")
            ),
        },
    }


@router.get("/api/claude/settings")
def get_claude_settings() -> dict[str, Any]:
    return _settings_response()


@router.put("/api/claude/settings")
def set_claude_settings(body: dict[str, Any], request: Request) -> dict[str, Any]:
    """Change the fields that are sent; null goes back to the deployment config."""
    _require_admin(request)
    if on_models_page(load_config()) and (
        moved := {"review_model", "verify_model", "effort"} & {*body}
    ):
        raise HTTPException(
            status_code=400,
            detail={"field": sorted(moved)[0], "message": "Set this under Settings, Models"},
        )
    merged = load_settings().model_dump()
    merged.update(body)
    # Never echo a rejected value back: it could be a pasted credential.
    try:
        settings = ClaudeSettings.model_validate(merged)
    except ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first["loc"])[:60]
        raise HTTPException(
            status_code=400,
            detail={"field": field, "message": _FIELD_MESSAGES.get(field, first["msg"])},
        ) from None
    for field in ("review_model", "verify_model"):
        if (model := getattr(settings, field)) is not None:
            try:
                claude_model(model)
            except LLMError:
                raise HTTPException(
                    status_code=400,
                    detail={"field": field, "message": "Not a Claude model or alias"},
                ) from None
    save_settings(settings)
    return _settings_response()


def _claude_in_use(config: MiraConfig) -> bool:
    """Whether a missing login matters at all on this deployment."""
    return (
        active_backend(config.llm) == "claude-cli"
        or (load_settings().engine or config.review.engine) == "claude_code"
        or any(r.review_engine == "claude_code" for r in _api._app_db.list_repos())
    )


async def _runner_status(config: MiraConfig) -> RunnerStatus:
    global _status_cache
    claude = claude_config(config)
    key = f"{claude.runner_url}|{claude.command}|{claude.config_dir}|{claude.auth_mode}"
    if _status_cache and _status_cache[1] == key and _status_cache[0] > time.monotonic():
        return _status_cache[2]
    try:
        status = await asyncio.wait_for(get_runner(claude).status(), _STATUS_TIMEOUT)
    except TimeoutError:
        status = RunnerStatus(auth_mode=claude.auth_mode, error="The status check timed out")
    except Exception as exc:  # noqa: BLE001 - a broken runner is a status, not a 500
        error = claude_error("claude_runner_unreachable", detail=type(exc).__name__)
        status = RunnerStatus(auth_mode=claude.auth_mode, error=error.safe_message)
    _status_cache = (time.monotonic() + _STATUS_TTL, key, status)
    return status


@router.get("/api/claude/status")
async def get_claude_status() -> dict[str, Any]:
    config = load_config()
    status = await _runner_status(config)
    pause = get_pause()
    return {
        **status.model_dump(),
        "error": redact(status.error),
        # The mode is the server's: an unreachable runner cannot report it.
        "auth_mode": config.claude.auth_mode,
        "runner": "remote" if config.claude.runner_url else "local",
        "in_use": _claude_in_use(config),
        "pause": {"until": pause.until, "message": redact(pause.message)} if pause else None,
    }


@router.post("/api/claude/pause/clear")
def clear_claude_pause(request: Request) -> dict[str, int]:
    """Resume now: the resume loop picks the waiting jobs up on its next round."""
    _require_admin(request)
    clear_pause()
    return {"jobs_due": _api._app_db.wake_usage_limited_jobs(time.time())}
