"""A stand-in ``claude`` executable for tests. No model, no network, no env settings.

Use the ``fake_claude`` fixture (tests/conftest.py)::

    fake_claude.set("ok_structured", structured={"a": 1})
    runner = LocalRunner(command=fake_claude.command, config_dir=..., retry_delay=0)
    ...
    call = fake_claude.calls()[0]  # argv, env_names, env, stdin, cwd, system_prompt

``set(*scenarios, **options)``: each ``-p`` run takes the next scenario, the last
one repeats. Options: ``text``, ``structured``, ``usage``, ``cost``, ``reset``
(limit messages), ``logged_in``.

Scenarios: ok_text, ok_structured, usage (all usage fields), session_limit,
weekly_limit, not_logged_in, model_not_found, credit, rate_429, overloaded_529,
api_error (``message``, ``status``), max_turns, schema_retries, missing_structured, invalid_structured, slow (also
starts a child that writes ``child.pid``), truncated, garbage, stderr_exit, huge.

``install(directory)`` writes a wrapper (.cmd on Windows) that runs this file
with ``--fake-dir directory``; scenario and recordings live in that directory.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

_RECORDED_VALUES = (
    "HOME",
    "CLAUDE_CONFIG_DIR",
    "DISABLE_AUTOUPDATER",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
)


class FakeClaude:
    def __init__(self, directory: Path, command: str) -> None:
        self.directory = directory
        self.command = command
        self.set("ok_text")

    def set(self, *scenarios: str, **options: object) -> None:
        (self.directory / "scenario.json").write_text(
            json.dumps({"scenarios": list(scenarios), **options}), encoding="utf-8"
        )
        (self.directory / "calls.jsonl").unlink(missing_ok=True)

    def calls(self) -> list[dict]:
        log = self.directory / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def install(directory: Path) -> FakeClaude:
    directory.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).resolve()
    if os.name == "nt":
        wrapper = directory / "claude.cmd"
        wrapper.write_text(
            f'@"{sys.executable}" "{script}" --fake-dir "{directory}" %*\n', encoding="utf-8"
        )
    else:
        wrapper = directory / "claude"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" --fake-dir "{directory}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    return FakeClaude(directory, str(wrapper))


def _result(**fields: object) -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 1,
        "duration_ms": 5,
        "result": "",
        "total_cost_usd": 0.01,
        "usage": {"input_tokens": 10, "output_tokens": 5},
        **fields,
    }


def _api_error(message: str, status: int | None = None) -> dict:
    return _result(is_error=True, result=message, api_error_status=status)


def _output(scenario: str, options: dict) -> dict:
    reset = options.get("reset", "3:45pm")
    errors = {
        "session_limit": (f"You've hit your session limit · resets {reset}", 429),
        "weekly_limit": (f"You've hit your weekly limit · resets {reset}", 429),
        "not_logged_in": ("Not logged in · Please run /login", 401),
        "model_not_found": (
            "There's an issue with the selected model (claude-x). It may not exist or "
            "you may not have access to it.",
            404,
        ),
        "credit": ("Credit balance is too low", 400),
        "rate_429": ("API Error: Request rejected (429) · temporary capacity issue", 429),
        "overloaded_529": ("API Error: Repeated 529 Overloaded errors", 529),
    }
    if scenario in errors:
        return _api_error(*errors[scenario])
    if scenario == "api_error":
        return _api_error(str(options["message"]), options.get("status"))
    if scenario == "max_turns":
        return _result(subtype="error_max_turns", is_error=True, errors=["max turns"])
    if scenario == "schema_retries":
        return _result(subtype="error_max_structured_output_retries", is_error=True, errors=[])
    if scenario == "ok_structured":
        return _result(result="done", structured_output=options.get("structured", {"ok": True}))
    if scenario == "missing_structured":
        return _result(result="done")
    if scenario == "invalid_structured":
        return _result(result="done", structured_output=["wrong"])
    if scenario == "usage":
        return _result(
            result=options.get("text", "hello"),
            total_cost_usd=options.get("cost", 0.25),
            usage=options.get(
                "usage",
                {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "cache_read_input_tokens": 1000,
                    "cache_creation_input_tokens": 200,
                },
            ),
        )
    return _result(result=options.get("text", "hello"))


def main() -> None:
    directory = Path(sys.argv[2])
    argv = sys.argv[3:]
    options = json.loads((directory / "scenario.json").read_text(encoding="utf-8"))
    logged_in = options.get("logged_in", True)

    if argv == ["--version"]:
        print("9.9.9 (Claude Code)")
        return
    if argv == ["auth", "status"]:
        status = {"loggedIn": logged_in, "authMethod": "claude.ai" if logged_in else "none"}
        print(json.dumps({**status, "email": "someone@example.com", "orgName": "Example"}))
        sys.exit(0 if logged_in else 1)

    system = ""
    if "--system-prompt-file" in argv:
        path = argv[argv.index("--system-prompt-file") + 1]
        system = Path(path).read_text(encoding="utf-8")
    call = {
        "argv": argv,
        "env_names": sorted(os.environ),
        "env": {k: os.environ[k] for k in _RECORDED_VALUES if k in os.environ},
        "stdin": sys.stdin.buffer.read().decode("utf-8", errors="replace"),
        "cwd": os.getcwd(),
        "system_prompt": system,
    }
    log = directory / "calls.jsonl"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(call) + "\n")
    count = len(log.read_text(encoding="utf-8").splitlines())
    scenarios = options["scenarios"]
    scenario = scenarios[min(count, len(scenarios)) - 1]

    if scenario == "slow":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        (directory / "child.pid").write_text(str(child.pid), encoding="utf-8")
        time.sleep(60)
    elif scenario == "truncated":
        cut = json.dumps(_result(result=options.get("text", "hello")))[:-5]
        print(cut)
        sys.exit(int(options.get("exit", 0)))
    elif scenario == "garbage":
        sys.stdout.buffer.write(b"\xff\xfe not json {oops\n")
    elif scenario == "stderr_exit":
        print("boom sk-ant-oat01-SECRETSECRET Bearer abc.def", file=sys.stderr)
        sys.exit(3)
    elif scenario == "huge":
        for _ in range(400):
            sys.stdout.write("x" * 65536)
    else:
        output = _output(scenario, options)
        sys.stdout.buffer.write(json.dumps(output).encode("utf-8") + b"\n")
        sys.exit(1 if output["is_error"] else 0)


if __name__ == "__main__":
    main()
