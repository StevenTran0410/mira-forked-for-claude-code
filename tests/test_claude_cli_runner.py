from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime
from pathlib import Path

import pytest

from mira.claude_code import cli as cli_module
from mira.claude_code.cli import LocalRunner, find_result, schema_problem
from mira.claude_code.limits import is_usage_limit, parse_reset, reset_time
from mira.claude_code.types import ClaudeRequest
from mira.exceptions import LLMError, NonRetriableLLMError, UsageLimitError

SCHEMA = {
    "type": "object",
    "required": ["ok"],
    "properties": {"ok": {"type": "boolean", "description": "a < b & c | d"}},
}
PLANTED = {
    "CLAUDE_CODE_OAUTH_TOKEN": "planted-oauth",
    "ANTHROPIC_AUTH_TOKEN": "planted-auth",
    "ANTHROPIC_API_KEY": "planted-key",
    "GITHUB_TOKEN": "planted-gh",
    "DATABASE_URL": "postgres://planted",
    "MIRA_RUNNER_SECRET": "planted-runner-secret",
}


@pytest.fixture
def runner(fake_claude, tmp_path):
    return LocalRunner(fake_claude.command, str(tmp_path / "config"), retry_delay=0)


def request(**kwargs) -> ClaudeRequest:
    return ClaudeRequest(**{"prompt": "review this", "model": "sonnet", **kwargs})


def option(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


async def test_one_shot_invocation_is_locked_down(runner, fake_claude, monkeypatch, tmp_path):
    for name, value in PLANTED.items():
        monkeypatch.setenv(name, value)
    result = await runner.run(request(prompt="SECRET-PROMPT", system_prompt="be strict"))

    assert result.text == "hello"
    call = fake_claude.calls()[0]
    argv = call["argv"]
    for flag in (
        "-p",
        "--restricted",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
    ):
        assert flag in argv
    assert option(argv, "--tools") == ""
    assert option(argv, "--setting-sources") == ""
    assert option(argv, "--permission-mode") == "dontAsk"
    assert option(argv, "--permission-prompts") == "none"
    assert not {"Bash", "Write", "Edit", "WebFetch"} & set(",".join(argv).split(","))
    assert "SECRET-PROMPT" not in " ".join(argv)
    assert call["stdin"] == "SECRET-PROMPT"
    assert call["system_prompt"] == "be strict"
    assert not set(PLANTED) & set(call["env_names"])
    assert call["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "config")
    assert call["env"]["HOME"] != os.environ.get("HOME")
    assert call["env"]["DISABLE_AUTOUPDATER"] == "1"
    assert call["env"]["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"
    assert not Path(call["cwd"]).exists()


@pytest.mark.parametrize("checkout", [None, "abc_1"])
async def test_tools_are_denied_the_login_and_proc(fake_claude, monkeypatch, tmp_path, checkout):
    (tmp_path / "checkouts" / "abc_1").mkdir(parents=True)
    # The directory comes from the effective configuration, here the environment.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "log[in]"))
    runner = LocalRunner(fake_claude.command, checkout_dir=str(tmp_path / "checkouts"))
    await runner.run(request(checkout=checkout))

    call = fake_claude.calls()[0]
    deny = json.loads(option(call["argv"], "--settings"))["permissions"]["deny"]
    posix = (tmp_path / "log[in]").as_posix().replace("[in]", "\\[in\\]")
    if posix[1] == ":":
        posix = f"/{posix[0].lower()}{posix[2:]}"
    assert deny == [f"Read(/{posix}/**)", "Read(//proc/**)"]


async def test_api_key_mode_passes_only_the_api_key(fake_claude, monkeypatch, tmp_path):
    for name, value in PLANTED.items():
        monkeypatch.setenv(name, value)
    runner = LocalRunner(fake_claude.command, str(tmp_path), auth_mode="api_key")
    await runner.run(request())
    names = set(fake_claude.calls()[0]["env_names"])
    assert set(PLANTED) & names == {"ANTHROPIC_API_KEY"}


async def test_api_key_mode_without_key_never_starts(fake_claude, monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    runner = LocalRunner(fake_claude.command, str(tmp_path), auth_mode="api_key")
    with pytest.raises(NonRetriableLLMError) as error:
        await runner.run(request())
    assert error.value.code == "claude_not_logged_in"
    assert fake_claude.calls() == []
    status = await runner.status()
    assert status.installed and not status.logged_in
    assert "ANTHROPIC_API_KEY" in status.error


async def test_structured_output_and_schema_survive_the_command_line(runner, fake_claude):
    fake_claude.set("ok_structured")
    result = await runner.run(request(json_schema=SCHEMA, effort="high"))
    assert result.structured == {"ok": True}
    argv = fake_claude.calls()[0]["argv"]
    assert json.loads(option(argv, "--json-schema")) == SCHEMA
    assert option(argv, "--effort") == "high"


async def test_off_effort_is_omitted(runner, fake_claude):
    await runner.run(request(effort="off"))
    assert "--effort" not in fake_claude.calls()[0]["argv"]


async def test_usage_fields(runner, fake_claude):
    fake_claude.set("usage")
    usage = (await runner.run(request())).usage
    assert (usage.input_tokens, usage.output_tokens) == (100, 20)
    assert (usage.cache_read_tokens, usage.cache_write_tokens) == (1000, 200)
    assert usage.cost_usd == 0.25


async def test_checkout_review_gets_read_only_tools(fake_claude, tmp_path):
    (tmp_path / "checkouts" / "abc_1").mkdir(parents=True)
    runner = LocalRunner(
        fake_claude.command, str(tmp_path), checkout_dir=str(tmp_path / "checkouts")
    )
    await runner.run(request(checkout="abc_1"))
    call = fake_claude.calls()[0]
    assert option(call["argv"], "--tools") == "Read,Grep,Glob"
    assert Path(call["cwd"]).resolve() == (tmp_path / "checkouts" / "abc_1").resolve()


@pytest.mark.parametrize("bad", ["", ".", "..", "../x", "a/b", "a\\b", "missing", "file", "x" * 81])
async def test_checkout_escapes_are_refused(fake_claude, tmp_path, bad):
    root = tmp_path / "checkouts"
    root.mkdir()
    (root / "file").write_text("x")
    runner = LocalRunner(fake_claude.command, str(tmp_path), checkout_dir=str(root))
    with pytest.raises(NonRetriableLLMError) as error:
        await runner.run(request(checkout=bad))
    assert error.value.code == "claude_bad_checkout"
    assert fake_claude.calls() == []


async def test_symlinked_checkout_is_refused(fake_claude, tmp_path):
    root = tmp_path / "checkouts"
    (root / "real").mkdir(parents=True)
    try:
        (root / "link").symlink_to(root / "real", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks need extra rights here")
    runner = LocalRunner(fake_claude.command, str(tmp_path), checkout_dir=str(root))
    with pytest.raises(NonRetriableLLMError):
        await runner.run(request(checkout="link"))


@pytest.mark.parametrize(
    ("scenario", "code", "attempts"),
    [
        ("not_logged_in", "claude_not_logged_in", 1),
        ("model_not_found", "claude_model_unavailable", 1),
        ("credit", "claude_credit_exhausted", 1),
        ("rate_429", "claude_rate_limited", 2),
        ("overloaded_529", "claude_rate_limited", 2),
        ("max_turns", "claude_max_turns", 1),
        ("schema_retries", "claude_schema_failed", 2),
        ("missing_structured", "claude_schema_failed", 2),
        ("invalid_structured", "claude_schema_failed", 2),
        ("truncated", "claude_malformed_output", 2),
        ("garbage", "claude_malformed_output", 2),
        ("stderr_exit", "claude_exit_failed", 1),
    ],
)
async def test_failures(runner, fake_claude, scenario, code, attempts):
    fake_claude.set(scenario)
    with pytest.raises(LLMError) as error:
        await runner.run(request(json_schema=SCHEMA))
    assert error.value.code == code
    assert len(fake_claude.calls()) == attempts
    assert isinstance(error.value, NonRetriableLLMError) == (attempts == 1)


async def test_retry_succeeds_and_counts_both_attempts(runner, fake_claude):
    fake_claude.set("rate_429", "ok_text")
    result = await runner.run(request())
    assert result.text == "hello"
    assert result.usage.input_tokens == 20


@pytest.mark.parametrize("scenario", ["session_limit", "weekly_limit"])
async def test_usage_limit_is_not_retried(runner, fake_claude, scenario):
    fake_claude.set(scenario)
    with pytest.raises(UsageLimitError) as error:
        await runner.run(request())
    assert error.value.resets_at > datetime.now().timestamp()
    assert len(fake_claude.calls()) == 1


async def test_secrets_stay_out_of_errors_and_logs(runner, fake_claude, caplog):
    fake_claude.set("stderr_exit")
    with caplog.at_level(logging.DEBUG), pytest.raises(LLMError) as error:
        await runner.run(request(prompt="SECRET-PROMPT"))
    seen = f"{error.value} {error.value.safe_message} {caplog.text}"
    assert "[redacted]" in str(error.value)
    assert "SECRETSECRET" not in seen
    assert "abc.def" not in seen
    assert "SECRET-PROMPT" not in seen


async def test_oversized_prompt_and_output(runner, fake_claude, monkeypatch):
    with pytest.raises(NonRetriableLLMError) as error:
        await runner.run(request(prompt="x" * (cli_module.MAX_PROMPT_BYTES + 1)))
    assert error.value.code == "claude_prompt_too_large"
    assert fake_claude.calls() == []

    monkeypatch.setattr(cli_module, "MAX_OUTPUT_BYTES", 1024 * 1024)
    fake_claude.set("huge")
    with pytest.raises(LLMError) as error:
        await runner.run(request())
    assert error.value.code == "claude_malformed_output"


async def test_missing_command_and_flag_like_model(fake_claude, tmp_path):
    with pytest.raises(NonRetriableLLMError) as error:
        await LocalRunner(str(tmp_path / "nope")).run(request())
    assert error.value.code == "claude_command_not_found"
    with pytest.raises(NonRetriableLLMError) as error:
        await LocalRunner(fake_claude.command).run(request(model="--tools"))
    assert error.value.code == "claude_model_unavailable"


async def _wait_for_file(path: Path) -> None:
    for _ in range(200):
        if path.exists() and path.read_text():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the fake never started")


async def _assert_dead(pid: int) -> None:
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
            return
        await asyncio.sleep(0.05)
    raise AssertionError("child process survived")


async def test_timeout(runner, fake_claude):
    fake_claude.set("slow")
    with pytest.raises(NonRetriableLLMError) as error:
        await asyncio.wait_for(runner.run(request(timeout_seconds=3)), 30)
    assert error.value.code == "claude_timeout"


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX only")
@pytest.mark.parametrize("how", ["timeout", "cancel"])
async def test_the_whole_process_group_is_killed(runner, fake_claude, how):
    fake_claude.set("slow")
    pid_file = fake_claude.directory / "child.pid"
    task = asyncio.create_task(runner.run(request(timeout_seconds=3 if how == "timeout" else 60)))
    await _wait_for_file(pid_file)
    if how == "cancel":
        task.cancel()
    with pytest.raises((LLMError, asyncio.CancelledError)):
        await task
    await _assert_dead(int(pid_file.read_text()))


async def test_concurrency_is_limited(fake_claude, tmp_path, monkeypatch):
    runner = LocalRunner(fake_claude.command, str(tmp_path), concurrency=1)
    running, peak = 0, 0

    async def attempt(*args):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return cli_module.ClaudeResult()

    monkeypatch.setattr(runner, "_attempt", attempt)
    await asyncio.gather(*(runner.run(request()) for _ in range(4)))
    assert peak == 1


async def test_status_keeps_only_login_fields(runner, fake_claude):
    status = await runner.status()
    assert status.installed and status.logged_in
    assert (status.version, status.auth_method) == ("9.9.9", "claude.ai")
    assert "example" not in status.model_dump_json().lower()
    fake_claude.set("ok_text", logged_in=False)
    status = await runner.status()
    assert status.installed and not status.logged_in


def test_find_result_is_tolerant():
    result = {"type": "result", "result": "a"}
    assert find_result(f"warning: x\n[oops\n{json.dumps(result)}\n") == result
    assert find_result(json.dumps([{"type": "system"}, result])) == result
    assert find_result(json.dumps([result])[:-5]) is None
    assert find_result("") is None
    assert find_result("[" * 100000) is None


def test_schema_problem():
    schema = {
        "type": "object",
        "required": ["items"],
        "properties": {
            "items": {"type": "array", "items": {"enum": ["a"]}},
            "n": {"type": ["integer", "null"]},
        },
    }
    assert schema_problem({"items": ["a"], "n": None}, schema) == ""
    assert "missing" in schema_problem({}, schema)
    assert "items[0]" in schema_problem({"items": ["b"]}, schema)
    assert "n is not" in schema_problem({"items": [], "n": True}, schema)


# Wednesday 2026-03-04, local time.
def at(hour: int, minute: int = 0, day: int = 4) -> float:
    return datetime(2026, 3, day, hour, minute).timestamp()


@pytest.mark.parametrize(
    ("message", "now", "expected"),
    [
        ("resets 3:45pm", at(10), at(15, 45)),
        ("resets 3pm", at(16), at(15, day=5)),
        ("resets 12:00am", at(23, 59), at(0, day=5)),
        ("resets 12:00am", at(0), at(0, day=5)),
        ("resets 12pm", at(11, 59), at(12)),
        ("resets Mon 12:00am", at(10), at(0, day=9)),
        ("resets Wed 9am", at(10), at(9, day=11)),
        ("resets Wed 11am", at(10), at(11)),
        ("resets Tue 1:00am", at(23, day=9), at(1, day=10)),
        ("resets Mar 9", at(10), at(0, day=9)),
        ("resets March 9 at 3pm", at(10), at(15, day=9)),
        ("resets Mar 1", at(10), datetime(2027, 3, 1).timestamp()),
    ],
)
def test_parse_reset(message, now, expected):
    assert parse_reset(f"You've hit your session limit · {message}", now) == expected


def test_parse_reset_with_timezone():
    now = datetime.fromisoformat("2026-03-04T10:00:00+00:00").timestamp()
    expected = datetime.fromisoformat("2026-03-04T15:00:00+00:00").timestamp()
    assert parse_reset("resets 3pm (UTC)", now) == expected
    assert parse_reset("resets 15:00 UTC", now) == expected


@pytest.mark.parametrize("message", ["You've hit your weekly limit", "resets soon", "resets 25:00"])
def test_unknown_reset_waits_half_an_hour(message):
    assert reset_time(message, 1000.0) == 2800.0


@pytest.mark.parametrize("name", ["session ", "weekly ", "Opus ", "Sonnet ", ""])
def test_limit_messages(name):
    assert is_usage_limit(f"You've hit your {name}limit")


def test_other_limits_are_not_usage_limits():
    assert not is_usage_limit("You've hit your monthly spend limit")
    assert is_usage_limit("You've hit your monthly spend limit · your session limit resets 3pm")
    assert not is_usage_limit("You've used 85% of your session limit · resets 3:45pm")
