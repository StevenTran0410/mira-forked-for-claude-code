"""Fake host and model around a real engine and a real app database."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

from mira.config import MiraConfig
from mira.core.engine import ReviewEngine
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.models import PRInfo

URL = "https://github.com/acme/app/pull/1"
DIFF = "--- /dev/null\n+++ b/app.py\n@@ -0,0 +1,2 @@\n+first = 1\n+second = 2\n"


def make_db(tmp_path, monkeypatch) -> AppDatabase:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    db = AppDatabase(url=str(tmp_path / "app.db"), admin_password="synthetic")
    db.register_repo("acme", "app", 7)
    monkeypatch.setattr(api, "_app_db", db)
    return db


def make_info(**values) -> PRInfo:
    info = PRInfo(
        "Test", "", "main", "change", URL, 1, "acme", "app", head_sha="a" * 40, author="dev"
    )
    for name, value in values.items():
        setattr(info, name, value)
    return info


def make_provider(info: PRInfo | None = None, diff: str = DIFF) -> MagicMock:
    """``provider.comments`` holds the PR's comment bodies as they currently read."""
    provider = MagicMock()
    provider.comments = []

    async def find(_info, _marker):
        return next((i for i, body in enumerate(provider.comments) if "mira" in body.lower()), None)

    async def post(_info, body):
        provider.comments.append(body)

    async def update(_info, index, body):
        provider.comments[index] = body

    async def post_review(_info, result, **_kwargs):
        receipt = result.begin_delivery()
        receipt.begin(*range(len(result.comments)))
        receipt.acknowledge(*range(len(result.comments)))
        return [0] * len(result.comments)

    provider.get_pr_info = AsyncMock(return_value=info or make_info())
    provider.get_pr_diff = AsyncMock(return_value=diff)
    provider.get_all_bot_threads = AsyncMock(return_value=[])
    provider.find_bot_comment = AsyncMock(side_effect=find)
    provider.post_comment = AsyncMock(side_effect=post)
    provider.update_comment = AsyncMock(side_effect=update)
    provider.post_review = AsyncMock(side_effect=post_review)
    provider.start_check_run = AsyncMock(return_value=123)
    provider.finish_check_run = AsyncMock()
    provider.resolve_threads = AsyncMock(return_value=1)
    return provider


def make_llm() -> MagicMock:
    llm = MagicMock()
    llm.count_tokens.return_value = 100
    llm.usage = {"prompt_tokens": 10, "completion_tokens": 5, "calls": 1}
    llm.usage_limit = None
    llm.review = AsyncMock(
        return_value=json.dumps(
            {
                "comments": [
                    {
                        "path": "app.py",
                        "line": 1,
                        "severity": "blocker",
                        "category": "bug",
                        "title": "Broken",
                        "body": "Fix it.",
                        "confidence": 1.0,
                    }
                ]
            }
        )
    )
    llm.walkthrough = AsyncMock(
        return_value=json.dumps(
            {
                "summary": "Adds two values.",
                "change_groups": [],
                "confidence_score": {"score": 5, "label": "Safe to merge", "reason": "ok"},
            }
        )
    )
    return llm


def make_engine(provider, llm=None, bot_name="my-bot", **review) -> ReviewEngine:
    config = MiraConfig()
    config.review.overlap.enabled = False
    for name in (
        "agentic_tools",
        "security_pass",
        "dependency_overlap",
        "secrets_scan",
        "walkthrough",
        "include_summary",
        "self_critique",
        "auto_resolve_conversations",
        "code_context",
    ):
        setattr(config.review, name, False)
    for name, value in review.items():
        setattr(config.review, name, value)
    return ReviewEngine(config, llm or make_llm(), provider, bot_name=bot_name)


def check(provider) -> tuple[str, str]:
    """(conclusion, summary) of the finished check run."""
    call = provider.finish_check_run.await_args
    return call.args[2], call.kwargs["summary"]
