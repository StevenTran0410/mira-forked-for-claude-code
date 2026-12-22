from __future__ import annotations

import logging

import httpx
import pytest
from click.testing import CliRunner

from mira.claude_code.cli import LocalRunner
from mira.claude_code.client import RemoteRunner, get_runner
from mira.claude_code.runner_server import create_runner_app
from mira.claude_code.types import ClaudeRequest
from mira.cli import main
from mira.config import ClaudeConfig, load_config
from mira.exceptions import ConfigError, LLMError, NonRetriableLLMError, UsageLimitError

SECRET = "test-runner-secret-0123456789"


@pytest.fixture
def local(fake_claude, tmp_path):
    (tmp_path / "checkouts").mkdir()
    return LocalRunner(
        fake_claude.command,
        str(tmp_path / "config"),
        checkout_dir=str(tmp_path / "checkouts"),
        retry_delay=0,
    )


@pytest.fixture
def app(local):
    return create_runner_app(SECRET, local)


def remote(app, secret: str = SECRET) -> RemoteRunner:
    return RemoteRunner("http://runner", secret, transport=httpx.ASGITransport(app=app))


def client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://runner")


def request(**kwargs) -> ClaudeRequest:
    return ClaudeRequest(**{"prompt": "SECRET-PROMPT", "model": "sonnet", **kwargs})


@pytest.mark.parametrize("secret", ["", "short"])
def test_refuses_to_start_without_a_secret(secret, monkeypatch):
    monkeypatch.setenv("MIRA_RUNNER_SECRET", secret)
    with pytest.raises(ConfigError):
        create_runner_app()
    result = CliRunner().invoke(main, ["claude-runner"])
    assert result.exit_code != 0
    assert "MIRA_RUNNER_SECRET" in result.output


async def test_round_trip(app, fake_claude):
    fake_claude.set("usage")
    result = await remote(app).run(request())
    assert result.text == "hello"
    assert result.usage.cache_read_tokens == 1000
    status = await remote(app).status()
    assert status.logged_in and status.version == "9.9.9"


@pytest.mark.parametrize("header", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "x"}])
async def test_requires_the_bearer_secret(app, fake_claude, header):
    async with client(app) as http:
        assert (await http.post("/run", json={}, headers=header)).status_code == 401
        assert (await http.get("/status", headers=header)).status_code == 401
        assert (await http.get("/health")).status_code == 200
    with pytest.raises(LLMError) as error:
        await remote(app, "another-secret-0123456789").run(request())
    assert error.value.code == "claude_runner_unreachable"
    assert fake_claude.calls() == []


async def test_docs_are_disabled(app):
    async with client(app) as http:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await http.get(path)).status_code == 404


async def test_bad_requests_echo_nothing(app, caplog):
    auth = {"Authorization": f"Bearer {SECRET}"}
    async with client(app) as http:
        invalid = await http.post(
            "/run", json={"prompt": "SECRET-PROMPT", "max_turns": 0}, headers=auth
        )
        escape = await http.post("/run", json=request(checkout="../etc").model_dump(), headers=auth)
    assert invalid.status_code == 400
    assert escape.status_code == 400
    assert escape.json()["code"] == "claude_bad_checkout"
    assert "SECRET-PROMPT" not in invalid.text + escape.text + caplog.text


@pytest.mark.parametrize(
    ("scenario", "kind", "code"),
    [
        ("session_limit", UsageLimitError, "claude_usage_limit"),
        ("not_logged_in", NonRetriableLLMError, "claude_not_logged_in"),
        ("overloaded_529", LLMError, "claude_rate_limited"),
        ("stderr_exit", NonRetriableLLMError, "claude_exit_failed"),
    ],
)
async def test_errors_keep_their_class(app, local, fake_claude, caplog, scenario, kind, code):
    fake_claude.set(scenario)
    with pytest.raises(LLMError) as direct:
        await local.run(request())
    with caplog.at_level(logging.DEBUG), pytest.raises(LLMError) as error:
        await remote(app).run(request())
    assert type(error.value) is type(direct.value) is kind
    assert error.value.code == code
    assert error.value.safe_message == direct.value.safe_message
    if kind is UsageLimitError:
        assert error.value.resets_at == direct.value.resets_at
    seen = f"{error.value} {caplog.text}"
    for secret in (SECRET, "SECRET-PROMPT", "SECRETSECRET"):
        assert secret not in seen


async def test_crash_hides_the_traceback(caplog):
    class Broken:
        async def run(self, job):
            raise RuntimeError(job.prompt)

    with pytest.raises(LLMError) as error:
        await remote(create_runner_app(SECRET, Broken())).run(request())
    assert error.value.code == "claude_exit_failed"
    assert "SECRET-PROMPT" not in f"{error.value} {caplog.text}"


async def test_unreachable_runner():
    runner = RemoteRunner("http://127.0.0.1:18099", SECRET)
    with pytest.raises(LLMError) as error:
        await runner.run(request())
    assert error.value.code == "claude_runner_unreachable"
    assert (await runner.status()).error


def test_get_runner(monkeypatch):
    monkeypatch.setenv("MIRA_RUNNER_SECRET", SECRET)
    assert isinstance(get_runner(ClaudeConfig(runner_url="http://runner:8100")), RemoteRunner)
    assert get_runner(ClaudeConfig()) is get_runner(ClaudeConfig())


def test_environment_fills_the_claude_block_and_the_file_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("MIRA_CLAUDE_AUTH", "api_key")
    monkeypatch.setenv("MIRA_CLAUDE_CONCURRENCY", "3")
    monkeypatch.setenv("MIRA_CHECKOUT_DIR", "from-env")
    monkeypatch.setenv("MIRA_CLAUDE_ACCOUNT", "octocat")
    path = tmp_path / "config.yml"
    path.write_text("claude:\n  checkout_dir: from-file\n")
    claude = load_config(path, trust_execution_settings=True, use_dashboard=False).claude
    assert (claude.auth_mode, claude.concurrency, claude.account) == ("api_key", 3, "octocat")
    assert claude.checkout_dir == "from-file"
