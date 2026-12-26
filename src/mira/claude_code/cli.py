"""Run Claude Code as a locked-down subprocess."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import weakref
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any

from mira.claude_code.errors import RETRY_CODES, claude_error, redact
from mira.claude_code.limits import is_usage_limit, reset_time
from mira.claude_code.types import (
    AuthMode,
    ClaudeRequest,
    ClaudeResult,
    ClaudeUsage,
    RunnerStatus,
)
from mira.exceptions import LLMError, UsageLimitError

logger = logging.getLogger(__name__)

MAX_PROMPT_BYTES = 9 * 1024 * 1024
MAX_OUTPUT_BYTES = 20 * 1024 * 1024
_MAX_STDERR_BYTES = 64 * 1024
_STATUS_TIMEOUT = 15
_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
# Leading alphanumeric keeps a model name from being read as a flag.
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]\-]{0,100}")
_CHECKOUT_ID = re.compile(r"[A-Za-z0-9_\-]{1,80}")
_ENV_KEYS = frozenset(
    {
        "PATH",
        "LANG",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "https_proxy",
        "http_proxy",
        "no_proxy",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
    }
)


def resolve_checkout(checkout_dir: str, checkout_id: str) -> Path:
    """The real directory directly below ``checkout_dir`` named by ``checkout_id``."""
    if not checkout_dir:
        raise claude_error("claude_bad_checkout", detail="no checkout directory is configured")
    if not _CHECKOUT_ID.fullmatch(checkout_id):
        raise claude_error("claude_bad_checkout", detail="invalid checkout id")
    root = Path(checkout_dir).resolve()
    path = root / checkout_id
    if path.is_symlink() or not path.is_dir() or path.resolve().parent != root:
        raise claude_error("claude_bad_checkout", detail="checkout does not exist")
    return path


def _read_deny(path: str) -> str:
    """A Read rule (it covers Grep and Glob too) for everything below ``path``."""
    posix = Path(path).as_posix()
    if posix[1:2] == ":":  # the CLI matches a Windows drive as /c/...
        posix = f"/{posix[0].lower()}{posix[2:]}"
    # A leading // anchors at the file system root; the rest is gitignore syntax.
    escaped = re.sub(r"([*?\[\]])", r"\\\1", posix.rstrip("/"))
    return f"Read(/{escaped}/**)"


def _json_arg(value: Any) -> str:
    text = json.dumps(value, separators=(",", ":"))
    # Valid JSON escapes, so a Windows .cmd shim sees no shell metacharacters.
    for char in "&|<>^%":
        text = text.replace(char, f"\\u{ord(char):04x}")
    return text


def schema_problem(value: Any, schema: dict[str, Any], path: str = "$") -> str:
    """First mismatch against type, required, enum, items and properties, else ""."""
    checks = {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "boolean": lambda v: isinstance(v, bool),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "null": lambda v: v is None,
    }
    expected = schema.get("type")
    if expected:
        types = expected if isinstance(expected, list) else [expected]
        if not any(checks.get(t, lambda _: True)(value) for t in types):
            return f"{path} is not {' or '.join(types)}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path} is not an allowed value"
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                return f"{path}.{key} is missing"
        for key, sub in schema.get("properties", {}).items():
            if key in value and (problem := schema_problem(value[key], sub, f"{path}.{key}")):
                return problem
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            if problem := schema_problem(item, schema["items"], f"{path}[{index}]"):
                return problem
    return ""


def _json_values(text: str) -> Iterator[Any]:
    """Every top-level JSON value starting on its own line; noise is skipped."""
    decoder = json.JSONDecoder()
    end = 0
    for match in re.finditer(r"^[ \t]*(?=[\[{])", text, re.MULTILINE):
        if match.end() < end:
            continue
        try:
            value, end = decoder.raw_decode(text, match.end())
        except (ValueError, RecursionError):
            continue
        yield value


def find_result(text: str) -> dict[str, Any] | None:
    """The last ``type == "result"`` object, alone or inside an event array."""
    found = None
    for value in _json_values(text):
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, dict) and item.get("type") == "result":
                found = item
    return found


def classify_failure(message: str, status: int | None, model: str) -> LLMError | None:
    """Map a CLI error text and HTTP status to a catalog error, or None."""
    low = message.lower()
    if is_usage_limit(message):
        return claude_error("claude_usage_limit", resets_at=reset_time(message), message=message)
    if re.search(
        r"credit balance|spend limit|shared budget|individual usage limit|group's budget"
        r"|usage credits",
        low,
    ):
        return claude_error("claude_credit_exhausted", detail=message)
    if status in (401, 403) or re.search(
        r"not logged in|please run /login|invalid api key|oauth|failed to authenticate"
        r"|login expired|authentication_error|does not have access to claude"
        r"|has disabled (?:api key authentication|claude subscription access)"
        r"|organization has been disabled",
        low,
    ):
        return claude_error("claude_not_logged_in", detail=message)
    if status == 404 or re.search(
        r"issue with the selected model|may not exist|not a recognized model id"
        r"|model ['\"][^'\"]+['\"] not found|not available with the claude",
        low,
    ):
        return claude_error("claude_model_unavailable", model=model, detail=message)
    if status == 413 or re.search(
        r"prompt is too long|input is too long|context limit reached|request too large \(max", low
    ):
        return claude_error("claude_prompt_too_large", detail=message)
    if (status is not None and (status == 429 or status >= 500)) or re.search(
        r"overloaded|temporarily limiting|request rejected \(429\)|api error: 5\d\d"
        r"|response above may be incomplete",
        low,
    ):
        return claude_error("claude_rate_limited", detail=message)
    return None


def _number(value: Any) -> float:
    return value if isinstance(value, (int, float)) else 0


def _usage_of(result: dict[str, Any]) -> ClaudeUsage:
    raw = result.get("usage")
    usage = raw if isinstance(raw, dict) else {}
    return ClaudeUsage(
        input_tokens=int(_number(usage.get("input_tokens"))),
        output_tokens=int(_number(usage.get("output_tokens"))),
        cache_read_tokens=int(_number(usage.get("cache_read_input_tokens"))),
        cache_write_tokens=int(_number(usage.get("cache_creation_input_tokens"))),
        cost_usd=float(_number(result.get("total_cost_usd"))),
    )


def _model_of(result: dict[str, Any]) -> str:
    used = result.get("modelUsage")
    if not isinstance(used, dict) or not used:
        return ""
    written = {
        name: _number(u.get("outputTokens")) if isinstance(u, dict) else 0
        for name, u in used.items()
    }
    return str(max(written, key=lambda name: written[name]))[:100]


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill the CLI and everything it spawned."""
    if sys.platform != "win32":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except PermissionError:
            pass
    elif proc.returncode is None:
        with suppress(OSError):
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False
            )
    if proc.returncode is None:
        with suppress(ProcessLookupError):
            proc.kill()


class _OutputTooLarge(Exception):
    pass


async def _feed(stream: asyncio.StreamWriter, data: bytes) -> None:
    with suppress(BrokenPipeError, ConnectionResetError):
        stream.write(data)
        await stream.drain()
    stream.close()


async def _read_capped(stream: asyncio.StreamReader, limit: int) -> bytes:
    buffer = bytearray()
    while chunk := await stream.read(65536):
        buffer += chunk
        if len(buffer) > limit:
            raise _OutputTooLarge
    return bytes(buffer)


async def _read_tail(stream: asyncio.StreamReader, limit: int) -> bytes:
    buffer = bytearray()
    while chunk := await stream.read(65536):
        buffer = (buffer + chunk)[-limit:]
    return bytes(buffer)


class LocalRunner:
    def __init__(
        self,
        command: str = "claude",
        config_dir: str | None = None,
        auth_mode: AuthMode = "subscription",
        concurrency: int = 2,
        checkout_dir: str = "",
        retry_delay: float = 5.0,
    ) -> None:
        self.command = command
        self.config_dir = config_dir
        self.auth_mode: AuthMode = auth_mode
        self.concurrency = concurrency
        self.checkout_dir = checkout_dir
        self.retry_delay = retry_delay
        # An asyncio semaphore belongs to one event loop.
        self._slots: weakref.WeakKeyDictionary[Any, asyncio.Semaphore] = weakref.WeakKeyDictionary()
        self._limit_hits = 0
        self._last_limit: tuple[float, str] = (0.0, "")

    def _slot(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if loop not in self._slots:
            self._slots[loop] = asyncio.Semaphore(self.concurrency)
        return self._slots[loop]

    def _executable(self) -> str:
        found = shutil.which(self.command)
        if not found:
            raise claude_error("claude_command_not_found", command=self.command)
        return os.path.abspath(found)

    def _config_dir(self) -> str:
        config_dir = (
            self.config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
        )
        return os.path.abspath(os.path.expanduser(config_dir))

    def _env(self, home: str, temp: str) -> dict[str, str]:
        """Allowlist only: no service credential or OAuth token reaches the CLI."""
        env = {k: v for k, v in os.environ.items() if k in _ENV_KEYS or k.startswith("LC_")}
        env.update(
            HOME=home,
            USERPROFILE=home,
            TMPDIR=temp,
            TMP=temp,
            TEMP=temp,
            CLAUDE_CONFIG_DIR=self._config_dir(),
            DISABLE_AUTOUPDATER="1",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            CLAUDE_CODE_DISABLE_CLAUDE_MDS="1",
            CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
            # One run lasts minutes; writing to the one-hour cache costs 60% more.
            FORCE_PROMPT_CACHING_5M="1",
        )
        if self.auth_mode == "api_key" and (key := os.environ.get("ANTHROPIC_API_KEY")):
            env["ANTHROPIC_API_KEY"] = key
        return env

    def _missing_key(self) -> bool:
        # Without this an api_key deployment would silently use a subscription login.
        return self.auth_mode == "api_key" and not os.environ.get("ANTHROPIC_API_KEY")

    def _argv(self, request: ClaudeRequest, system_file: str) -> list[str]:
        # The CLI's login and the parent process environment stay out of reach of its tools.
        deny = [_read_deny(self._config_dir()), "Read(//proc/**)"]
        argv = [
            self._executable(),
            "-p",
            "--output-format",
            "json",
            "--model",
            request.model,
            "--restricted",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--disable-slash-commands",
            "--permission-mode",
            "dontAsk",
            "--permission-prompts",
            "none",
            "--no-session-persistence",
            "--max-turns",
            str(request.max_turns),
            "--system-prompt-file",
            system_file,
        ]
        if request.effort in _EFFORTS:
            argv += ["--effort", request.effort]
        argv += ["--settings", _json_arg({"permissions": {"deny": deny}})]
        if request.json_schema is not None:
            argv += ["--json-schema", _json_arg(request.json_schema)]
        argv += ["--tools", "Read,Grep,Glob" if request.checkout is not None else ""]
        return argv

    async def _execute(
        self, argv: list[str], env: dict[str, str], cwd: str, stdin: bytes, timeout: float
    ) -> tuple[int, bytes, bytes]:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=cwd,
            start_new_session=os.name == "posix",
        )
        assert proc.stdin and proc.stdout and proc.stderr
        feed = asyncio.ensure_future(_feed(proc.stdin, stdin))
        out = asyncio.ensure_future(_read_capped(proc.stdout, MAX_OUTPUT_BYTES))
        err = asyncio.ensure_future(_read_tail(proc.stderr, _MAX_STDERR_BYTES))
        done = asyncio.ensure_future(proc.wait())
        tasks: tuple[asyncio.Future[Any], ...] = (feed, out, err, done)
        try:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout)
            return done.result(), out.result(), err.result()
        finally:
            # Also after a normal exit: a straggler in the group must not outlive the run.
            _kill_tree(proc)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # wait() needs every pipe at EOF, and a full pipe nobody reads stays paused.
            for stream in (proc.stdout, proc.stderr):
                while await stream.read(65536):
                    pass
            await proc.wait()

    async def run(self, request: ClaudeRequest) -> ClaudeResult:
        if request.auth_mode and request.auth_mode != self.auth_mode:
            raise claude_error(
                "claude_auth_mode_mismatch", expected=request.auth_mode, actual=self.auth_mode
            )
        if not _MODEL.fullmatch(request.model):
            raise claude_error(
                "claude_model_unavailable", model=request.model, detail="invalid model name"
            )
        if self._missing_key():
            raise claude_error("claude_not_logged_in", detail="ANTHROPIC_API_KEY is not set")
        prompt = request.prompt.encode("utf-8", errors="replace")
        if len(prompt) > MAX_PROMPT_BYTES:
            raise claude_error("claude_prompt_too_large", detail=f"{len(prompt)} bytes")
        checkout = (
            resolve_checkout(self.checkout_dir, request.checkout)
            if request.checkout is not None
            else None
        )
        spent = ClaudeUsage()
        hits = self._limit_hits
        async with self._slot():
            # A limit hit while this run was queued applies to it too.
            if hits != self._limit_hits:
                resets_at, message = self._last_limit
                raise claude_error("claude_usage_limit", resets_at=resets_at, message=message)
            attempt = 1
            while True:
                try:
                    result = await self._attempt(request, prompt, checkout, spent)
                    result.usage = spent
                    return result
                except LLMError as exc:
                    if attempt >= 2 or exc.code not in RETRY_CODES:
                        if spent != ClaudeUsage():
                            exc.usage = spent  # type: ignore[attr-defined]
                        if isinstance(exc, UsageLimitError):
                            self._limit_hits += 1
                            self._last_limit = (exc.resets_at, str(exc))
                        raise
                    logger.warning("Claude run failed (%s), retrying once", exc.code)
                    attempt += 1
                    await asyncio.sleep(self.retry_delay)

    async def _attempt(
        self, request: ClaudeRequest, prompt: bytes, checkout: Path | None, spent: ClaudeUsage
    ) -> ClaudeResult:
        with tempfile.TemporaryDirectory(prefix="mira-claude-", ignore_cleanup_errors=True) as root:
            home, cwd, temp = (os.path.join(root, name) for name in ("home", "cwd", "tmp"))
            for path in (home, cwd, temp):
                os.mkdir(path, 0o700)
            system_file = os.path.join(root, "system.txt")
            Path(system_file).write_text(
                request.system_prompt or "You are a code review assistant.",
                encoding="utf-8",
                errors="replace",
            )
            argv = self._argv(request, system_file)
            try:
                code, stdout, stderr = await self._execute(
                    argv,
                    self._env(home, temp),
                    str(checkout) if checkout else cwd,
                    prompt,
                    request.timeout_seconds,
                )
            except TimeoutError as exc:
                raise claude_error("claude_timeout", seconds=request.timeout_seconds) from exc
            except _OutputTooLarge as exc:
                raise claude_error("claude_malformed_output", detail="output too large") from exc
            except FileNotFoundError as exc:
                raise claude_error("claude_command_not_found", command=self.command) from exc
            except OSError as exc:
                raise claude_error(
                    "claude_exit_failed", exit_code="none", detail=type(exc).__name__
                ) from exc
        return self._parse(request, code, stdout, stderr, spent)

    def _parse(
        self, request: ClaudeRequest, code: int, stdout: bytes, stderr: bytes, spent: ClaudeUsage
    ) -> ClaudeResult:
        text = stdout.decode("utf-8", errors="replace")
        err_text = stderr.decode("utf-8", errors="replace").strip()
        data = find_result(text)
        if data is None:
            if code == 0:
                raise claude_error(
                    "claude_malformed_output", detail=f"no result object in {len(stdout)} bytes"
                )
            # Plain-text failures only; stdout may hold model output, so it is not quoted.
            # Cut-off JSON holds model text too, which may merely quote an error.
            plain = "" if text.lstrip().startswith(("{", "[")) else text[:2000]
            failure = classify_failure(f"{err_text}\n{plain}", None, request.model)
            raise failure or claude_error("claude_exit_failed", exit_code=code, detail=err_text)

        usage = _usage_of(data)
        spent.add(usage)
        subtype = str(data.get("subtype") or "")
        is_error = bool(data.get("is_error"))
        if is_error or subtype != "success":
            errors = data.get("errors")
            message = str(
                data.get("result")
                or "; ".join(map(str, errors if isinstance(errors, list) else []))
                or subtype
                or err_text
            )
            if subtype == "error_max_turns":
                raise claude_error("claude_max_turns", detail=message)
            if subtype == "error_max_structured_output_retries":
                raise claude_error("claude_schema_failed", detail=message)
            status = data.get("api_error_status")
            failure = classify_failure(
                message, status if isinstance(status, int) else None, request.model
            )
            raise failure or claude_error("claude_exit_failed", exit_code=code, detail=message)
        if code != 0:
            raise claude_error("claude_exit_failed", exit_code=code, detail=err_text)

        structured = data.get("structured_output")
        if request.json_schema is not None:
            if structured is None:
                raise claude_error("claude_schema_failed", detail="structured_output is missing")
            if problem := schema_problem(structured, request.json_schema):
                raise claude_error("claude_schema_failed", detail=problem)
        return ClaudeResult(
            text=str(data.get("result") or ""),
            structured=structured,
            usage=usage,
            num_turns=int(_number(data.get("num_turns"))),
            duration_ms=int(_number(data.get("duration_ms"))),
            model=_model_of(data),
        )

    async def status(self) -> RunnerStatus:
        status = RunnerStatus(auth_mode=self.auth_mode)
        with tempfile.TemporaryDirectory(prefix="mira-claude-", ignore_cleanup_errors=True) as root:
            env = self._env(root, root)
            try:
                exe = self._executable()
                code, stdout, _ = await self._execute(
                    [exe, "--version"], env, root, b"", _STATUS_TIMEOUT
                )
                version = re.search(r"\d+\.\d+\.\d+[\w.\-]*", stdout.decode(errors="replace"))
                if code != 0 or not version:
                    status.error = "Claude Code did not report a version"
                    return status
                status.installed, status.version = True, version.group()
                _, stdout, _ = await self._execute(
                    [exe, "auth", "status"], env, root, b"", _STATUS_TIMEOUT
                )
            except LLMError as exc:
                status.error = exc.safe_message
                return status
            except (TimeoutError, OSError, _OutputTooLarge) as exc:
                logger.warning("Claude status check failed: %s", redact(type(exc).__name__))
                status.error = "Claude Code status check failed"
                return status

        auth = next(
            (v for v in _json_values(stdout.decode(errors="replace")) if isinstance(v, dict)), None
        )
        if auth is None:
            status.error = "Claude Code did not report its login status"
            return status
        status.logged_in = auth.get("loggedIn") is True
        method = str(auth.get("authMethod") or "none")
        status.auth_method = method if re.fullmatch(r"[A-Za-z_.]{1,32}", method) else "unknown"
        if self._missing_key():
            status.logged_in = False
            status.error = "API key mode is selected but ANTHROPIC_API_KEY is not set"
        elif not status.logged_in:
            status.error = "Claude Code is not signed in"
        return status
