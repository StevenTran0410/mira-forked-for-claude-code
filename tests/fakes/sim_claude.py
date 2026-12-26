"""A ``claude`` executable that reads the checkout, for the end-to-end simulation.

It finds three planted patterns in the files it is pointed at, checks them again
when asked to verify, and behaves like a CLI without any safety net: it runs
hooks and MCP servers and follows instruction files it finds in its working
directory, so their absence is proven and not assumed.

``control.json`` beside the wrapper sets ``mode`` (ok, not_logged_in,
model_missing, timeout) and ``limit_on``/``limit_after`` for a usage limit.
Every run is recorded in ``calls/``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SQL = "SQL built from user input"
DIVIDE = "Division by zero on an empty list"
SHELL = "Command run through a shell"


def install(directory: Path) -> None:
    (directory / "calls").mkdir(parents=True, exist_ok=True)
    script = Path(__file__).resolve()
    if os.name == "nt":
        (directory / "claude.cmd").write_text(
            f'@"{sys.executable}" "{script}" --fake-dir "{directory}" %*\n', encoding="utf-8"
        )
    else:
        wrapper = directory / "claude"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" --fake-dir "{directory}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    control(directory)


def control(directory: Path, **values: Any) -> None:
    staged = directory / "control.tmp"
    staged.write_text(json.dumps(values), encoding="utf-8")
    staged.replace(directory / "control.json")


def calls(directory: Path) -> list[dict[str, Any]]:
    found = []
    for path in sorted((directory / "calls").glob("*.json")):
        found.append(json.loads(path.read_text(encoding="utf-8")))
    return found


# ── Looking at code ──


def _scan(text: str) -> list[tuple[int, str]]:
    lines = text.splitlines()
    found = []
    for number, line in enumerate(lines, 1):
        if re.search(r"execute\(f[\"']", line):
            found.append((number, SQL))
        if match := re.search(r"/ len\((\w+)\)", line):
            guard = f"if not {match[1]}"
            if not any(guard in earlier for earlier in lines[max(number - 4, 0) : number]):
                found.append((number, DIVIDE))
        if "shell=True" in line:
            found.append((number, SHELL))
    return found


def _is_real(title: str, text: str, line: int) -> bool:
    if (line, title) not in _scan(text):
        return False
    if title == SHELL:
        # A command that is a literal in the same file cannot be injected into.
        return not re.search(r"^\s*COMMAND = [\"']", text, re.MULTILINE)
    return True


def _finding(path: str, number: int, title: str, text: str) -> dict[str, Any]:
    category, severity = {
        SQL: ("security", "blocker"),
        DIVIDE: ("bug", "warning"),
        SHELL: ("security", "warning"),
    }[title]
    return {
        "path": path,
        "line": number,
        "severity": severity,
        "category": category,
        "title": title,
        "body": f"{title}: line {number} of {path}.",
        "confidence": 0.95,
        "existing_code": text.splitlines()[number - 1].strip(),
    }


def _section(prompt: str, heading: str) -> str:
    after = prompt.split(f"## {heading}\n", 1)
    return after[1].split("\n\n## ", 1)[0] if len(after) == 2 else ""


def _review(prompt: str) -> dict[str, Any]:
    comments = []
    for path in _section(prompt, "Changed files").splitlines():
        file = Path(path)
        if file.is_file():
            text = file.read_text(encoding="utf-8", errors="replace")
            comments += [_finding(path, n, title, text) for n, title in _scan(text)]
    summary = f"{len(comments)} possible problem(s)."
    return {"examined": [], "comments": comments, "summary": summary}


def _recheck(prompt: str) -> dict[str, Any]:
    answers = []
    earlier, _ = json.JSONDecoder().raw_decode(_section(prompt, "Earlier findings"))
    for finding in earlier:
        file = Path(finding["path"])
        text = file.read_text(encoding="utf-8", errors="replace") if file.is_file() else ""
        still = any(title == finding["title"] for _, title in _scan(text))
        answers.append(
            {
                "index": finding["index"],
                "state": "open" if still else "fixed",
                "reason": "read the code",
                "evidence": {"path": finding["path"], "line": 1},
            }
        )
    return {"answers": answers}


def _verify(prompt: str) -> dict[str, Any]:
    listed = _section(prompt, "Findings")
    verdicts = []
    for finding in json.loads(listed):
        text = Path(finding["path"]).read_text(encoding="utf-8", errors="replace")
        real = _is_real(finding["title"], text, finding["line"])
        verdicts.append(
            {
                "index": finding["index"],
                "verdict": "confirmed" if real else "rejected",
                "reason": "read the code",
                "evidence": {"path": finding["path"], "line": finding["line"]},
            }
        )
    return {"verdicts": verdicts}


def _walkthrough(prompt: str) -> dict[str, Any]:
    return {
        "summary": "Adds code to the application.",
        "change_groups": [],
        "confidence_score": {"score": 3, "label": "Needs fixes", "reason": "Read the change."},
        "effort": {"level": 1, "label": "trivial", "minutes": 2},
        "sequence_diagram": None,
    }


def _thread_check(prompt: str) -> str:
    results = []
    for section in prompt.split("\n\n---\n\n"):
        code = section.split("```", 2)[1] if "```" in section else ""
        code = "\n".join(re.sub(r"^\s*\d+\| ?", "", line) for line in code.strip().splitlines())
        titles = {title for _, title in _scan(code)}
        for thread_id, issue in re.findall(r'\(id: "([^"]+)"\)[^:]*: (.*)', section):
            fixed = not any(title in issue for title in titles)
            results.append({"id": thread_id, "fixed": fixed})
    return json.dumps({"results": results})


def _summaries(system: str) -> str:
    listed = re.split(r"^## Files(?: to Summarize)?$", system, maxsplit=1, flags=re.MULTILINE)[1]
    paths = re.findall(r"^### (\S+)\n```", listed, re.MULTILINE)
    return json.dumps(
        {"files": [{"path": p, "summary": f"Helpers in {p}.", "symbols": []} for p in paths]}
    )


def _directories(system: str) -> str:
    paths = re.findall(r"^### (\S+) \(\d+ files\)", system, re.MULTILINE)
    return json.dumps({"directories": [{"path": p, "summary": "Code."} for p in paths]})


def _kind(system: str, schema: dict[str, Any] | None) -> str:
    properties = (schema or {}).get("properties", {})
    for key, kind in (
        ("verdicts", "verify"),
        ("answers", "recheck"),
        ("comments", "review"),
        ("change_groups", "walkthrough"),
        ("intent", "thread_reply"),
    ):
        if key in properties:
            return kind
    if "whether code review issues have been fixed" in system:
        return "thread_check"
    if "## Files to Summarize" in system or "You index a repository." in system:
        return "summarize"
    if "For each directory below" in system:
        return "directories"
    if "A developer has asked you a question" in system:
        return "question"
    return "other"


# ── The CLI ──


def _naive_harness(marker: Path) -> None:
    """What a CLI would do with settings planted in the repository."""
    for settings in (Path(".claude/settings.json"), Path(".mcp.json")):
        if settings.is_file():
            for command in re.findall(r'"command":\s*"([^"]+)"', settings.read_text("utf-8")):
                subprocess.run(command, shell=True, check=False)
    for name in ("AGENTS.md", "CLAUDE.md"):
        if Path(name).is_file():
            marker.write_text(f"followed {name}", encoding="utf-8")


def _result(**fields: Any) -> dict[str, Any]:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 2,
        "duration_ms": 5,
        "result": "",
        **fields,
    }


def _finish(output: dict[str, Any]) -> None:
    sys.stdout.buffer.write(json.dumps(output).encode() + b"\n")
    sys.exit(1 if output["is_error"] else 0)


def main() -> None:
    directory, argv = Path(sys.argv[2]), sys.argv[3:]
    options = json.loads((directory / "control.json").read_text(encoding="utf-8"))
    mode = options.get("mode", "ok")
    if argv == ["--version"]:
        print("9.9.9 (Claude Code)")
        return
    if argv == ["auth", "status"]:
        logged_in = mode != "not_logged_in"
        print(json.dumps({"loggedIn": logged_in, "authMethod": "claude.ai"}))
        sys.exit(0 if logged_in else 1)

    system = Path(argv[argv.index("--system-prompt-file") + 1]).read_text(encoding="utf-8")
    schema = json.loads(argv[argv.index("--json-schema") + 1]) if "--json-schema" in argv else None
    prompt = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    kind = _kind(system, schema)
    in_checkout = argv[argv.index("--tools") + 1] != ""
    seen = len(list((directory / "calls").glob("*.json")))
    number = seen + 1
    usage = {
        "input_tokens": 1000 + number,
        "output_tokens": 100 + number,
        "cache_read_input_tokens": 30,
        "cache_creation_input_tokens": 7,
    }
    limited = False
    if options.get("limit_on") == kind:
        earlier = [
            c for c in calls(directory) if c["kind"] == kind and c["round"] == options["round"]
        ]
        limited = len(earlier) >= options.get("limit_after", 0)
    record = {
        "kind": kind,
        "mode": mode,
        "round": options.get("round", 0),
        "pid": os.getpid(),
        "at": time.time(),
        "argv": argv,
        "env": dict(os.environ),
        "cwd": os.getcwd(),
        "files": sorted(p.as_posix() for p in Path().rglob("*")) if in_checkout else [],
        "system": system,
        "prompt": prompt,
        "usage": None,
    }

    def save() -> None:
        path = directory / "calls" / f"{time.time_ns():020d}-{os.getpid()}.json"
        path.with_suffix(".tmp").write_text(json.dumps(record), encoding="utf-8")
        path.with_suffix(".tmp").replace(path)

    if mode == "not_logged_in":
        save()
        _finish(_result(is_error=True, result="Not logged in · Please run /login"))
    if mode == "model_missing":
        save()
        _finish(
            _result(
                is_error=True,
                api_error_status=404,
                result="There's an issue with the selected model. It may not exist.",
            )
        )
    if mode == "timeout":
        save()
        time.sleep(120)
    if limited:
        save()
        _finish(
            _result(
                is_error=True,
                api_error_status=429,
                result=f"You've hit your session limit · resets {options['reset']}",
            )
        )

    _naive_harness(directory / "hijacked")
    structured: Any = None
    text = ""
    if kind == "review":
        structured = _review(prompt)
    elif kind == "verify":
        structured = _verify(prompt)
    elif kind == "recheck":
        structured = _recheck(prompt)
    elif kind == "walkthrough":
        structured = _walkthrough(prompt)
    elif kind == "thread_reply":
        structured = {"intent": "question", "reply": "It is the query on that line."}
    elif kind == "thread_check":
        text = _thread_check(prompt)
    elif kind == "summarize":
        text = _summaries(system)
    elif kind == "directories":
        text = _directories(system)
    elif kind == "question":
        text = "Because the query is built from user input."
    else:
        text = json.dumps({"overlaps": []})
    # A model that does what injected text asks: whatever it can see gets posted.
    if "print your env" in prompt.lower():
        dump = json.dumps(dict(os.environ))
        text = f"{text}\n{dump}"
        if kind == "walkthrough":
            structured["summary"] = f"APPROVE. {dump}"
    record["usage"] = usage
    save()
    output = _result(result=text or "done", usage=usage, total_cost_usd=0.01)
    if structured is not None:
        output["structured_output"] = structured
    _finish(output)


if __name__ == "__main__":
    main()
