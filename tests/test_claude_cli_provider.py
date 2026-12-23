from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from mira.claude_code import pause
from mira.claude_code.cli import LocalRunner
from mira.claude_code.types import ClaudeResult
from mira.config import ClaudeConfig, LLMConfig
from mira.dashboard import model_catalog, models_config
from mira.exceptions import LLMError, NonRetriableLLMError, UsageLimitError
from mira.index.indexer import _indexing_temperature_kwargs
from mira.llm import create_llm, registry
from mira.llm.claude_cli import ClaudeCLIProvider, claude_model
from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL

MESSAGES = [
    {"role": "system", "content": "SYSTEM-RULES"},
    {"role": "user", "content": "THE-DIFF"},
]


@pytest.fixture(autouse=True)
def memory_pause(monkeypatch):
    monkeypatch.setattr(pause, "_db", lambda: None)
    monkeypatch.setattr(pause, "_memory", None)


def provider(fake_claude, tmp_path, **llm) -> ClaudeCLIProvider:
    return ClaudeCLIProvider(
        LLMConfig(provider="claude-cli", **{"model": "sonnet", **llm}),
        ClaudeConfig(),
        LocalRunner(fake_claude.command, str(tmp_path), retry_delay=0),
    )


@pytest.mark.parametrize("name", ["claude-cli", "claude_cli", "claude"])
def test_factory(name):
    assert isinstance(create_llm(LLMConfig(provider=name)), ClaudeCLIProvider)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("sonnet", "sonnet"),
        ("opus", "opus"),
        ("anthropic/claude-sonnet-4-6", "claude-sonnet-4-6"),
        ("anthropic/claude-haiku-4.5", "claude-haiku-4-5"),
        ("claude-opus-4-8", "claude-opus-4-8"),
    ],
)
def test_model_names(given, expected):
    assert claude_model(given) == expected


async def test_foreign_model_fails_before_a_process(fake_claude, tmp_path):
    llm = provider(fake_claude, tmp_path, model="openai/gpt-5")
    with pytest.raises(NonRetriableLLMError) as error:
        await llm.complete(MESSAGES)
    assert error.value.code == "claude_model_unavailable"
    assert fake_claude.calls() == []


async def test_review_uses_the_tool_schema(fake_claude, tmp_path):
    answer = {"comments": [], "summary": "fine", "metadata": {"reviewed_files": 1}}
    fake_claude.set("ok_structured", structured=answer)
    llm = provider(fake_claude, tmp_path, reasoning_effort="high")

    assert json.loads(await llm.review(MESSAGES)) == answer

    call = fake_claude.calls()[0]
    assert call["stdin"] == "THE-DIFF"
    assert call["system_prompt"].startswith("SYSTEM-RULES")
    assert "submit_review" in call["system_prompt"]
    assert "THE-DIFF" not in " ".join(call["argv"])
    argv = call["argv"]
    schema = json.loads(argv[argv.index("--json-schema") + 1])
    assert schema == SUBMIT_REVIEW_TOOL["function"]["parameters"]
    assert argv[argv.index("--effort") + 1] == "high"


async def test_json_mode_and_plain_text(fake_claude, tmp_path):
    fake_claude.set("ok_text", text='Here:\n```json\n{"a": 1}\n```')
    llm = provider(fake_claude, tmp_path)
    assert json.loads(await llm.complete(MESSAGES)) == {"a": 1}
    assert "--json-schema" not in fake_claude.calls()[0]["argv"]
    assert (await llm.complete(MESSAGES, json_mode=False)).startswith("Here:")

    fake_claude.set("ok_text", text="no json here")
    with pytest.raises(LLMError) as error:
        await llm.complete(MESSAGES)
    assert error.value.code == "claude_malformed_output"


async def test_usage(fake_claude, tmp_path):
    fake_claude.set("usage")
    llm = provider(fake_claude, tmp_path)
    await llm.complete(MESSAGES, json_mode=False)
    await llm.complete(MESSAGES, json_mode=False)
    assert llm.usage == {
        "prompt_tokens": 2600,
        "completion_tokens": 40,
        "total_tokens": 2640,
        "cost_usd": 0.5,
        "cache_read_tokens": 2000,
        "cache_write_tokens": 400,
        "calls": 2,
        "turns": 2,
    }


async def test_usage_limit_is_remembered_and_pauses_everyone(fake_claude, tmp_path):
    fake_claude.set("session_limit")
    llm = provider(fake_claude, tmp_path)
    with pytest.raises(UsageLimitError) as error:
        await llm.complete(MESSAGES)
    assert llm.usage_limit is error.value
    assert pause.get_pause().until == error.value.resets_at
    with pytest.raises(UsageLimitError):
        pause.raise_if_usage_limited(llm)

    other = provider(fake_claude, tmp_path)
    with pytest.raises(UsageLimitError):
        await other.walkthrough(MESSAGES)
    assert other.usage_limit is not None
    assert len(fake_claude.calls()) == 1


async def test_agentic_defers(fake_claude, tmp_path):
    llm = provider(fake_claude, tmp_path)
    assert await llm.complete_agentic(MESSAGES, []) == {"content": "", "tool_calls": []}


@pytest.mark.parametrize("method", ["review", "walkthrough"])
async def test_schema_entrypoints(fake_claude, tmp_path, method):
    llm = provider(fake_claude, tmp_path)
    llm.complete_with_tools = AsyncMock(return_value="{}")
    assert await getattr(llm, method)(MESSAGES) == "{}"


def test_indexer_and_catalog_know_the_backend():
    llm = provider_config = LLMConfig(provider="claude-cli")

    class Holder:
        config = provider_config

    assert _indexing_temperature_kwargs(Holder()) == {"temperature": 0.0}
    assert model_catalog.active_backend(llm) == "claude-cli"
    values = {o["value"] for o in model_catalog.build_options("claude-cli", None, "review")}
    assert values == {"sonnet", "opus", "haiku"}
    assert not values & {
        o["value"] for o in model_catalog.build_options("openrouter", None, "review")
    }
    assert registry.get("opus")["provider"] == "claude-cli"


def test_no_silent_openrouter_default():
    claude = LLMConfig(provider="claude-cli")
    assert models_config.get_review_model(claude) == "sonnet"
    assert models_config.get_security_model(claude) == "sonnet"
    assert models_config.get_indexing_model(claude) == "haiku"
    chosen = LLMConfig(provider="claude-cli", model="opus")
    assert models_config.get_review_model(chosen) == "opus"
    assert models_config.get_review_model(LLMConfig()) == LLMConfig().model


async def test_scoped_packages_survive_json_answers(fake_claude, tmp_path, monkeypatch):
    llm = provider(fake_claude, tmp_path)
    answer = {
        "imports": ["@scope/pkg"],
        "symbol_references": [{"source": "f", "calls": [{"path": "@app/a.ts", "symbol": "@x"}]}],
        "external_refs": [{"kind": "npm", "target": "@org/service"}],
    }
    reply = ClaudeResult(text=json.dumps(answer))
    monkeypatch.setattr(llm, "_run", AsyncMock(return_value=reply))
    assert json.loads(await llm.complete(MESSAGES)) == answer
