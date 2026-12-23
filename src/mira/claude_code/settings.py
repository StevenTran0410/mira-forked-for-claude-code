"""Claude settings an admin may change in the dashboard, layered over the config file."""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mira.config import ClaudeConfig, MiraConfig, PollingConfig

logger = logging.getLogger(__name__)

SETTINGS_KEY = "claude_settings"


class ClaudeSettings(BaseModel):
    """Unset (None) means: use the deployment config. No credential belongs here."""

    model_config = ConfigDict(extra="forbid")

    engine: Literal["builtin", "claude_code"] | None = None
    # GitHub logins only; an empty string clears the configured account.
    account: str | None = Field(default=None, pattern=r"^([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))?$")
    review_model: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,99}$")
    verify_model: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,99}$")
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    review_max_turns: int | None = Field(default=None, ge=5, le=200)
    timeout_seconds: int | None = Field(default=None, ge=60, le=7200)
    # Can only add the restriction: a deployment that forbids publishing wins.
    local_only: bool | None = None
    polling_enabled: bool | None = None
    # Another reviewer bot whose comments are shown beside ours; empty compares nothing.
    compare_bot: str | None = Field(
        default=None, pattern=r"^([A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?)?$"
    )
    polling_interval_seconds: int | None = Field(default=None, ge=20, le=3600)


def _db() -> Any:
    from mira.dashboard.api import _app_db

    return _app_db


def load_settings() -> ClaudeSettings:
    try:
        raw = _db().get_setting(SETTINGS_KEY)
        return ClaudeSettings.model_validate_json(raw) if raw else ClaudeSettings()
    except (ValidationError, ValueError):
        logger.warning("Stored Claude settings are invalid. Using the deployment config.")
    except Exception as exc:  # noqa: BLE001 - CLI use has no database
        logger.debug("Claude settings unavailable: %s", type(exc).__name__)
    return ClaudeSettings()


def save_settings(settings: ClaudeSettings) -> None:
    _db().set_setting(SETTINGS_KEY, json.dumps(settings.model_dump(exclude_none=True)))


def claude_config(config: MiraConfig) -> ClaudeConfig:
    values = load_settings().model_dump(exclude_none=True)
    return config.claude.model_copy(
        update={k: v for k, v in values.items() if k in ClaudeConfig.model_fields}
    )


def polling_config(config: MiraConfig) -> PollingConfig:
    stored = load_settings()
    update: dict[str, Any] = {}
    if stored.polling_enabled is not None:
        update["enabled"] = stored.polling_enabled
    if stored.polling_interval_seconds is not None:
        update["interval_seconds"] = stored.polling_interval_seconds
    return config.polling.model_copy(update=update)


def engine_for(config: MiraConfig, repo_engine: str = "") -> str:
    """Repo setting, then dashboard default, then config file."""
    if repo_engine in ("builtin", "claude_code"):
        return repo_engine
    return load_settings().engine or config.review.engine
