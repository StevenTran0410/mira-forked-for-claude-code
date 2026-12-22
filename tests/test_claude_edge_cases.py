from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from click.testing import CliRunner

from mira.claude_code import errors, pause
from mira.claude_code.cli import LocalRunner
from mira.claude_code.client import RemoteRunner
from mira.claude_code.limits import DEFAULT_WAIT_SECONDS, reset_time
from mira.claude_code.runner_server import create_runner_app
from mira.claude_code.types import ClaudeRequest
from mira.cli import main
from mira.config import ClaudeConfig, LLMConfig
from mira.dashboard import db as app_db
from mira.exceptions import LLMError, UsageLimitError
from mira.llm.claude_cli import ClaudeCLIProvider

SECRET = "test-runner-secret-0123456789"


@pytest.fixture(autouse=True)
def memory_pause(monkeypatch):
    monkeypatch.setattr(pause, "_db", lambda: None)
    monkeypatch.setattr(pause, "_memory", None)


@pytest.fixture
def runner(fake_claude, tmp_path):
    return LocalRunner(fake_claude.command, str(tmp_path / "config"), retry_delay=0)


def request(**kwargs) -> ClaudeRequest:
    return ClaudeRequest(**{"prompt": "review this", "model": "sonnet", **kwargs})


@pytest.mark.parametrize(
    ("message", "status", "code"),
    [
        ("This request exceeds your group's budget.", 429, "claude_credit_exhausted"),
        ("API Error: Usage credits required for 1M context", 429, "claude_credit_exhausted"),
        (
            "Usage credits ran out before the response was finished.",
            None,
            "claude_credit_exhausted",
        ),
        (
            "Claude stopped here because Fable 5.1 now requires usage credits.",
            None,
            "claude_credit_exhausted",
        ),
        (
            "Your account does not have access to Claude. Please login again",
            None,
            "claude_not_logged_in",
        ),
        ("Your organization has disabled API key authentication", None, "claude_not_logged_in"),
        ("Your organization has disabled Claude subscription access", None, "claude_not_logged_in"),
        ("API Error: 400 ... This organization has been disabled.", 400, "claude_not_logged_in"),
        ('Model "Sonnet5" is not a recognized model id.', None, "claude_model_unavailable"),
        ("Model 'claude-opus-9' not found", None, "claude_model_unavailable"),
        (
            "Claude Opus is not available with the Claude Pro plan.",
            None,
            "claude_model_unavailable",
        ),
        ("Context limit reached · /compact or /clear to continue", None, "claude_prompt_too_large"),
        ("Request too large (max 32MB).", None, "claude_prompt_too_large"),
        ("API Error: 500 Internal server error.", None, "claude_rate_limited"),
        (
            "API Error: Connection lost mid-response. The response above may be incomplete.",
            None,
            "claude_rate_limited",
        ),
    ],
)
async def test_documented_errors(runner, fake_claude, message, status, code):
    fake_claude.set("api_error", message=message, status=status)
    with pytest.raises(LLMError) as error:
        await runner.run(request())
    assert error.value.code == code


async def test_cut_off_output_quoting_a_limit_is_not_a_limit(runner, fake_claude):
    fake_claude.set("truncated", text="You've hit your session limit · resets 3pm", exit=1)
    with pytest.raises(LLMError) as error:
        await runner.run(request())
    assert error.value.code == "claude_exit_failed"


def _at(*parts: int, zone: str = "UTC", fold: int = 0) -> float:
    return datetime(*parts, tzinfo=ZoneInfo(zone), fold=fold).timestamp()


@pytest.mark.parametrize("text", ["resets Dec 31 at 11pm (UTC)", "resets Dec 1 (UTC)"])
def test_far_reset_is_not_trusted(text):
    now = _at(2026, 12, 31, 23, 30)
    assert reset_time(text, now) == now + DEFAULT_WAIT_SECONDS


def test_reset_in_the_repeated_dst_hour():
    zone = "America/New_York"
    now = _at(2026, 11, 1, 1, 45, zone=zone)
    assert reset_time(f"resets 1:30am ({zone})", now) == _at(2026, 11, 1, 1, 30, zone=zone, fold=1)
    now = _at(2026, 11, 1, 1, 10, zone=zone, fold=1)
    assert reset_time(f"resets 1:30am ({zone})", now) == _at(2026, 11, 1, 1, 30, zone=zone, fold=1)


async def test_unencodable_system_prompt(runner, fake_claude):
    await runner.run(request(system_prompt="bad \ud800 char"))
    assert fake_claude.calls()[0]["system_prompt"] == "bad ? char"


async def test_queued_runs_do_not_start_after_a_limit(fake_claude, tmp_path):
    fake_claude.set("session_limit")
    runner = LocalRunner(fake_claude.command, str(tmp_path), concurrency=1, retry_delay=0)
    results = await asyncio.gather(
        *(runner.run(request()) for _ in range(5)), return_exceptions=True
    )
    assert all(isinstance(r, UsageLimitError) for r in results)
    assert len({r.resets_at for r in results}) == 1
    assert len(fake_claude.calls()) == 1

    # A later run is the caller's decision, so a cleared pause works.
    fake_claude.set("ok_text")
    assert (await runner.run(request())).text == "hello"


@pytest.mark.parametrize(
    "secret",
    [
        "sk-" + "a1B2" * 6,
        "sk-proj-" + "x" * 30,
        "x-access-token:abc123@github.com/o/r.git",
        "AKIAIOSFODNN7EXAMPLE",
        "https://user:hunter2hunter2@host/path",
        "ghp_abcdefgh123",
    ],
)
@pytest.mark.parametrize("redact", [errors.redact, app_db.redact])
def test_redaction(redact, secret):
    cleaned = redact(f"failed: {secret} end")
    for part in ("a1B2a1B2", "x" * 30, "abc123", "IOSFODNN", "hunter2", "abcdefgh"):
        assert part not in cleaned
    assert cleaned.startswith("failed: ") and cleaned.endswith(" end")


def test_redaction_keeps_ordinary_words():
    text = "task-force-and-disk-usage-of-the-whole-build sk-short"
    assert errors.redact(text) == text


def test_redacting_a_long_word_is_quick():
    assert errors.trim_detail("a" * 2_000_000).startswith("a")


def _remote(local) -> RemoteRunner:
    app = create_runner_app(SECRET, local)
    return RemoteRunner("http://runner", SECRET, transport=httpx.ASGITransport(app=app))


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize(
    ("scenarios", "attempts"),
    [(("invalid_structured",), 2), (("max_turns",), 1), (("overloaded_529", "session_limit"), 2)],
)
async def test_failed_runs_are_counted(runner, fake_claude, remote, scenarios, attempts):
    fake_claude.set(*scenarios)
    llm = ClaudeCLIProvider(
        LLMConfig(provider="claude-cli", model="sonnet"),
        ClaudeConfig(),
        _remote(runner) if remote else runner,
    )
    tool = {"function": {"name": "t", "parameters": {"type": "object"}}}
    with pytest.raises(LLMError):
        await llm.complete_with_tools([{"role": "user", "content": "x"}], [tool])
    assert llm.usage["prompt_tokens"] == 10 * attempts
    assert llm.usage["completion_tokens"] == 5 * attempts
    assert llm.usage["cost_usd"] == pytest.approx(0.01 * attempts)
    assert llm.usage["calls"] == 1


@pytest.mark.parametrize("trusted", [True, False])
def test_review_command_hands_the_claude_block_to_the_provider(monkeypatch, tmp_path, trusted):
    seen = []

    class Engine:
        def __init__(self, **kwargs):
            seen.extend(kwargs[name] for name in ("llm", "indexing_llm", "security_llm"))

        async def review_diff(self, diff):
            raise LLMError("claude_timeout", seconds=1)

    monkeypatch.setattr("mira.cli.ReviewEngine", Engine)
    for name in ("MIRA_CLAUDE_ACCOUNT", "MIRA_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "deploy.yml"
    path.write_text("llm:\n  provider: claude-cli\nclaude:\n  command: my-claude\n")
    args = ["review", "--stdin", "--config", str(path)]
    if trusted:
        args.append("--trust-execution-settings")
    CliRunner().invoke(main, args, input="")

    if trusted:
        assert [llm.claude.command for llm in seen] == ["my-claude"] * 3
    else:
        # An untrusted file must not pick the executable.
        assert all(getattr(llm, "claude", ClaudeConfig()).command == "claude" for llm in seen)


@pytest.mark.parametrize(
    "text",
    [
        "the bearer token is logged",
        "Basic authentication-header is missing",
        "a token verification/refresh race",
    ],
)
def test_redaction_keeps_review_prose(text):
    assert errors.redact(text) == text


@pytest.mark.parametrize(
    "secret", ["Bearer AbCdEfGhIjKlMnOpQr", "token abcdefgh12345678", "Basic dXNlcjpwYXNzd29yZA=="]
)
def test_redaction_of_header_values(secret):
    assert errors.redact(secret).endswith("[redacted]")
