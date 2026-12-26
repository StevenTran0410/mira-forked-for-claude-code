"""A real engine and reviewer over the fake CLI and a mock GitHub download."""

from __future__ import annotations

import functools
from unittest.mock import AsyncMock

from mira.claude_code import checkout as co
from mira.claude_code import pause
from mira.claude_code.cli import LocalRunner
from mira.config import ClaudeConfig
from mira.core import claude_reviewer
from mira.core.claude_reviewer import ClaudeReviewer
from tests.checkout_fakes import entry, tarball, transport
from tests.review_fakes import make_engine, make_provider


def finding(**values) -> dict:
    return {
        "path": "app.py",
        "line": 1,
        "severity": "blocker",
        "category": "bug",
        "title": "Broken",
        "body": "Fix it.",
        "confidence": 0.95,
        "existing_code": "first = 1",
        **values,
    }


def verdict(index=0, value="confirmed", path="app.py", line=1) -> dict:
    return {
        "index": index,
        "verdict": value,
        "reason": "read it",
        "evidence": {"path": path, "line": line},
    }


def answer(comments=None, verdicts=None) -> dict:
    """One object that satisfies both the review and the verify schema."""
    return {
        "examined": [],
        "comments": [finding()] if comments is None else comments,
        "summary": "One problem.",
        "verdicts": [verdict()] if verdicts is None else verdicts,
    }


class Rig:
    def __init__(self, fake_claude, tmp_path, monkeypatch, files=None):
        self.fake = fake_claude
        self.checkout_dir = tmp_path / "co"
        self.config_dir = str(tmp_path / "cli-config")
        monkeypatch.setattr(pause, "_db", lambda: None)
        monkeypatch.setattr(pause, "_memory", None)
        self.downloads: list = []
        blob = tarball(*(files or [entry("app.py", "first = 1\nsecond = 2\n")]))
        monkeypatch.setattr(
            claude_reviewer,
            "checkout",
            functools.partial(co.checkout, transport=transport(blob, self.downloads)),
        )

    def provider(self, **kwargs):
        provider = make_provider(**kwargs)
        provider._resolve_token = AsyncMock(return_value="tok")
        return provider

    def engine(self, provider, llm=None, config_claude=None, **review):
        engine = make_engine(provider, llm, **review)
        claude = config_claude or ClaudeConfig(
            command=self.fake.command,
            config_dir=self.config_dir,
            checkout_dir=str(self.checkout_dir),
        )
        runner = LocalRunner(
            claude.command, claude.config_dir, checkout_dir=claude.checkout_dir, retry_delay=0
        )
        engine.claude_reviewer = ClaudeReviewer(claude, engine.config, runner)
        return engine

    def left_over(self) -> list:
        return list(self.checkout_dir.iterdir()) if self.checkout_dir.exists() else []
