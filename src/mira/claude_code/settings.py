"""Claude settings an admin may change in the dashboard, layered over the config file."""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mira.config import ClaudeConfig, MiraConfig, PollingConfig

logger = logging.getLogger(__name__)

SETTINGS_KEY = "claude_settings"
# Settings of the Models page and the fields they fill.
MODEL_KEYS = {"review_model": "review_model", "check_model": "verify_model"}


class ClaudeSettings(BaseModel):
    """Unset (None) means: use the deployment config. No credential belongs here."""

    model_config = ConfigDict(extra="forbid")

    engine: Literal["builtin", "claude_code"] | None = None
    # GitHub logins only; an empty string clears the configured account.
    account: str | None = Field(default=None, pattern=r"^([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))?$")
    review_model: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,99}$")
    verify_model: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,99}$")
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    report_small: bool | None = None
    review_max_turns: int | None = Field(default=None, ge=5, le=200)
    timeout_seconds: int | None = Field(default=None, ge=60, le=7200)
    # Can only add the restriction: a deployment that forbids publishing wins.
    local_only: bool | None = None
    polling_enabled: bool | None = None
    polling_interval_seconds: int | None = Field(default=None, ge=20, le=3600)


def _db() -> Any:
    from mira.dashboard.api import _app_db

    return _app_db


def load_settings() -> ClaudeSettings:
    try:
        raw = _db().get_setting(SETTINGS_KEY)
        values = json.loads(raw) if raw else {}
        # A setting that no longer exists must not cost the others, "local only" above all.
        for gone in ("compare_bot", "second_look"):
            values.pop(gone, None)
        return ClaudeSettings.model_validate(values)
    except (ValidationError, ValueError, AttributeError):
        logger.warning("Stored Claude settings are invalid. Using the deployment config.")
    except Exception as exc:  # noqa: BLE001 - CLI use has no database
        logger.debug("Claude settings unavailable: %s", type(exc).__name__)
    return ClaudeSettings()


def save_settings(settings: ClaudeSettings) -> None:
    _db().set_setting(SETTINGS_KEY, json.dumps(settings.model_dump(exclude_none=True)))


def on_models_page(config: MiraConfig) -> bool:
    """Whether everything runs on Claude Code, so that the Models page speaks for reviews too."""
    return config.llm.provider in ("claude-cli", "claude_cli", "claude")


def _models_page(config: MiraConfig) -> dict[str, str]:
    """What the Models page sets for the Claude Code engine; only what somebody chose."""
    if not on_models_page(config):
        return {}
    try:
        stored = {k: _db().get_setting(k) or "" for k in (*MODEL_KEYS, "review_thinking_mode")}
    except Exception as exc:  # noqa: BLE001 - CLI use has no database
        logger.debug("Model settings unavailable: %s", type(exc).__name__)
        return {}
    chosen = {field: stored[key] for key, field in MODEL_KEYS.items() if stored[key]}
    if mode := stored["review_thinking_mode"]:
        # The current models cannot stop thinking altogether; low is the least.
        chosen["effort"] = "low" if mode == "off" else mode
    return chosen


def claude_config(config: MiraConfig) -> ClaudeConfig:
    """The deployment's Claude settings with what was chosen in the dashboard."""
    values = load_settings().model_dump(exclude_none=True) | _models_page(config)
    if "verify_model" not in values and "verify_model" not in config.claude.model_fields_set:
        # Nobody named a model for the check, so it follows the review.
        values["verify_model"] = values.get("review_model", config.claude.review_model)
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
