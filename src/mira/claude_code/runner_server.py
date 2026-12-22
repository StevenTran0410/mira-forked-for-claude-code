"""HTTP front of the runner, so the CLI and its login can live in their own container."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from mira.claude_code.client import local_runner
from mira.claude_code.errors import claude_error
from mira.claude_code.types import ClaudeRequest, ClaudeResult, Runner
from mira.config import load_config
from mira.exceptions import ConfigError, LLMError, UsageLimitError
from mira.redact import install_log_scrubber

logger = logging.getLogger(__name__)

_MIN_SECRET = 16
# A 9 MB prompt can grow when JSON-escaped.
_MAX_BODY = 32 * 1024 * 1024


def _error(status: int, exc: LLMError) -> JSONResponse:
    usage = getattr(exc, "usage", None)
    return JSONResponse(
        status_code=status,
        content={
            "code": exc.code,
            "params": getattr(exc, "params", {}),
            "safe": exc.safe_message,
            "resets_at": exc.resets_at if isinstance(exc, UsageLimitError) else None,
            "usage": usage.model_dump() if usage else None,
        },
    )


async def _run_until_disconnect(
    runner: Runner, job: ClaudeRequest, request: Request
) -> ClaudeResult:
    """A caller that gave up must not leave the CLI spending tokens."""
    task = asyncio.ensure_future(runner.run(job))
    try:
        while not (await asyncio.wait({task}, timeout=1))[0]:
            if await request.is_disconnected():
                raise claude_error("claude_runner_unreachable", detail="caller disconnected")
        return task.result()
    finally:
        task.cancel()
        # Lets the runner kill its process group before this request ends.
        await asyncio.wait({task})


def create_runner_app(secret: str | None = None, runner: Runner | None = None) -> FastAPI:
    secret = os.environ.get("MIRA_RUNNER_SECRET", "") if secret is None else secret
    if len(secret) < _MIN_SECRET:
        raise ConfigError(f"MIRA_RUNNER_SECRET must be at least {_MIN_SECRET} characters")
    install_log_scrubber()
    runner = runner or local_runner(load_config(use_dashboard=False).claude)
    expected = f"Bearer {secret}".encode()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def authorised(request: Request) -> bool:
        given = request.headers.get("authorization", "").encode("utf-8", errors="replace")
        return hmac.compare_digest(given, expected)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/status")
    async def status(request: Request):
        if not authorised(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await runner.status()

    @app.post("/run")
    async def run(request: Request):
        if not authorised(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > _MAX_BODY:
                return JSONResponse({"error": "request too large"}, status_code=413)
        try:
            job = ClaudeRequest.model_validate_json(bytes(body))
        except ValueError:  # the validation text would echo the prompt
            return JSONResponse({"error": "invalid request"}, status_code=400)
        try:
            return await _run_until_disconnect(runner, job, request)
        except LLMError as exc:
            logger.warning("Claude run failed: %s", exc.code)
            return _error(400 if exc.code == "claude_bad_checkout" else 502, exc)
        except Exception as exc:  # no traceback: it could carry prompt text
            logger.error("Claude run crashed: %s", type(exc).__name__)
            failure = claude_error("claude_exit_failed", exit_code="none", detail="internal error")
            return _error(500, failure)

    return app
