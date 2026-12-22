"""A personal subscription may only be used for its owner's pull requests."""

from __future__ import annotations

import logging
from typing import Any, NamedTuple

from mira.claude_code.settings import claude_config, engine_for
from mira.config import MiraConfig
from mira.models import PRInfo

logger = logging.getLogger(__name__)

_CLAUDE_PROVIDERS = frozenset({"claude-cli", "claude_cli", "claude"})

NO_ACCOUNT = "subscription_account_missing"
OTHER_AUTHOR = "subscription_author"

_REASONS = {
    NO_ACCOUNT: (
        "Claude runs on a personal subscription, but no account is set. "
        "Set the Claude account, or use API key mode."
    ),
    OTHER_AUTHOR: (
        "Claude runs on a personal subscription, which only serves the account owner's own "
        "pull requests and commands. Use API key mode to cover everyone."
    ),
}


class Blocked(NamedTuple):
    code: str
    reason: str


def claude_allowed(
    auth_mode: str, account: str, pr_author: str, actor: str | None = None
) -> tuple[bool, str]:
    """``actor`` is who asked; None when nobody did (an automatic review)."""
    if auth_mode == "api_key":
        return True, ""
    owner = account.strip().casefold()
    if not owner:
        return False, _REASONS[NO_ACCOUNT]
    people = [pr_author] if actor is None else [pr_author, actor]
    if any(login.strip().casefold() != owner for login in people):
        return False, _REASONS[OTHER_AUTHOR]
    return True, ""


def repo_engine(owner: str, repo: str, platform: str = "github") -> str:
    """The repo's own review engine setting, "" to inherit."""
    try:
        from mira.dashboard.api import _app_db

        record = _app_db.get_repo(owner, repo, platform=platform)
        value = getattr(record, "review_engine", "")
        return value if isinstance(value, str) else ""
    except Exception as exc:  # noqa: BLE001 - CLI use and tests have no database
        logger.debug("Repo engine setting unavailable: %s", type(exc).__name__)
        return ""


def claude_is_used(config: MiraConfig, owner: str, repo: str, platform: str = "github") -> bool:
    return (
        config.llm.provider in _CLAUDE_PROVIDERS
        or engine_for(config, repo_engine(owner, repo, platform)) == "claude_code"
    )


def only_author(config: MiraConfig) -> str | None:
    """The one login whose pull requests the llm provider may read; None when unlimited."""
    if config.llm.provider not in _CLAUDE_PROVIDERS:
        return None
    claude = claude_config(config)
    if claude.auth_mode == "api_key":
        return None
    return claude.account.strip().casefold()


async def check_pr(
    config: MiraConfig,
    provider: Any,
    *,
    platform: str,
    owner: str,
    repo: str,
    pr_url: str,
    actor: str | None = None,
    pr_info: PRInfo | None = None,
) -> tuple[Blocked | None, PRInfo | None]:
    """Why Claude may not serve this pull request, and the PR facts if they were needed.

    A failed author lookup raises: unknown is not allowed.
    """
    if not claude_is_used(config, owner, repo, platform):
        return None, pr_info
    claude = claude_config(config)
    if claude.auth_mode == "api_key":
        return None, pr_info
    if pr_info is None or not pr_info.author:
        pr_info = await provider.get_pr_info(pr_url)
    # The account is a GitHub login; the same name elsewhere is someone else.
    author = pr_info.author if platform == "github" else ""
    allowed, reason = claude_allowed(claude.auth_mode, claude.account, author, actor)
    if allowed:
        return None, pr_info
    code = OTHER_AUTHOR if claude.account.strip() else NO_ACCOUNT
    return Blocked(code, reason), pr_info
