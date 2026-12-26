"""The Models page speaks for everything Claude Code does, reviews included."""

from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from mira.claude_code.cli import _model_of
from mira.claude_code.settings import SETTINGS_KEY, claude_config, load_settings
from mira.claude_code.types import ClaudeResult, ClaudeUsage
from mira.config import ClaudeConfig, LLMConfig, MiraConfig
from mira.llm.claude_cli import ClaudeCLIProvider
from tests.review_fakes import make_db
from tests.test_claude_settings_api import client_for

CLAUDE = MiraConfig(llm=LLMConfig(provider="claude-cli", model="sonnet"))


@pytest.fixture
def page(tmp_path, monkeypatch):
    db = make_db(tmp_path, monkeypatch)
    monkeypatch.setattr("mira.config.load_config", lambda *a, **k: CLAUDE)
    monkeypatch.setattr("mira.dashboard.routers.claude.load_config", lambda *a, **k: CLAUDE)
    client = client_for(db, admin=True)

    def save(**values):
        body = {"indexing_model": "", "review_model": "", "review_thinking_mode": "medium"}
        return client.put("/api/settings/models", json=body | values)

    client.db, client.save = db, save
    return client


def used():
    claude = claude_config(CLAUDE)
    return claude.review_model, claude.verify_model, claude.effort


def test_what_is_saved_on_the_page_is_what_reviews_use(page):
    assert used() == ("sonnet", "sonnet", "medium")
    assert page.save(review_model="haiku", review_thinking_mode="high").status_code == 200
    assert used() == ("haiku", "haiku", "high"), "the check follows the review"
    page.save(review_model="haiku", check_model="opus", review_thinking_mode="off")
    assert used() == ("haiku", "opus", "low"), "the models always think a little"

    shown = page.get("/api/settings/models").json()
    assert (shown["review_model"], shown["check_model"]) == ("haiku", "opus")
    assert (shown["review_source"], shown["check_source"]) == ("dashboard", "dashboard")
    page.save()
    assert used() == ("sonnet", "sonnet", "medium")


def test_a_value_from_the_former_place_counts_until_the_page_is_saved(page):
    page.db.set_setting(SETTINGS_KEY, json.dumps({"review_model": "opus", "account": "octocat"}))
    assert used()[:2] == ("opus", "opus")
    assert page.get("/api/settings/models").json()["review_source"] == "dashboard"
    page.save(review_model="haiku")
    assert used()[0] == "haiku"
    assert load_settings().review_model is None and load_settings().account == "octocat"
    refused = page.put("/api/claude/settings", json={"review_model": "opus"})
    assert refused.status_code == 400 and "Models" in refused.json()["detail"]["message"]


def test_a_model_claude_code_cannot_run_is_refused(page):
    assert page.save(review_model="gpt-4").status_code == 400
    assert page.save(check_model="gpt-4").status_code == 400
    assert used()[0] == "sonnet"


def test_another_provider_keeps_models_of_its_own_for_claude_code(page):
    page.db.set_setting("review_model", "openai/gpt-5.1")
    other = MiraConfig(llm=LLMConfig(), claude=ClaudeConfig(review_model="opus"))
    claude = claude_config(other)
    assert (claude.review_model, claude.verify_model) == ("opus", "opus")


async def test_the_model_that_ran_is_recorded_by_step():
    data = {"modelUsage": {"claude-haiku-5-5": {"outputTokens": 900}, "x": {"outputTokens": 5}}}
    assert _model_of(data) == "claude-haiku-5-5"
    assert _model_of({}) == _model_of({"modelUsage": {}}) == ""

    class Runner:
        async def run(self, request):
            usage = ClaudeUsage(input_tokens=10, output_tokens=5, cost_usd=0.5)
            return ClaudeResult(usage=usage, num_turns=3, model="claude-haiku-5-5")

    from mira.claude_code.types import ClaudeRequest

    provider = ClaudeCLIProvider(LLMConfig(), ClaudeConfig(), Runner())
    for _ in range(2):
        await provider.send(ClaudeRequest(prompt="x", model="haiku"), "check")
    assert provider.steps == {
        "check": {
            "calls": 2,
            "turns": 6,
            "tokens": 30,
            "cost_usd": 1.0,
            "models": ["claude-haiku-5-5"],
        }
    }


def test_the_routes_need_an_administrator(tmp_path, monkeypatch):
    viewer = client_for(make_db(tmp_path, monkeypatch), admin=False)
    body = {"indexing_model": "", "review_model": "haiku"}
    assert (
        viewer.put("/api/settings/models", json=body).status_code == HTTPException(403).status_code
    )
