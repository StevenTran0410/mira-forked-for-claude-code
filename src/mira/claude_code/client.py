"""HTTP client for a separate Claude runner, and runner selection."""

from __future__ import annotations

import os

import httpx

from mira.claude_code.checkout import default_checkout_dir
from mira.claude_code.cli import LocalRunner
from mira.claude_code.errors import claude_error
from mira.claude_code.types import (
    ClaudeRequest,
    ClaudeResult,
    ClaudeUsage,
    Runner,
    RunnerStatus,
)
from mira.config import ClaudeConfig
from mira.error_messages import LLM_ERROR_MESSAGES
from mira.exceptions import LLMError

_local: dict[tuple, LocalRunner] = {}


def _error_from(response: httpx.Response) -> LLMError:
    try:
        body = response.json()
        code = body["code"]
        if code.startswith("claude_") and code in LLM_ERROR_MESSAGES:
            error = claude_error(code, resets_at=body.get("resets_at"), **body.get("params", {}))
            if usage := body.get("usage"):
                error.usage = ClaudeUsage.model_validate(usage)  # type: ignore[attr-defined]
            return error
    except Exception:  # anything unexpected is reported as a runner failure below
        pass
    return claude_error("claude_runner_unreachable", detail=f"HTTP {response.status_code}")


class RemoteRunner:
    def __init__(
        self, url: str, secret: str, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.url = url.rstrip("/")
        self._secret = secret
        self._transport = transport

    def _client(self, timeout: float) -> httpx.AsyncClient:
        # The runner is an internal address: an outbound proxy must not see the secret.
        return httpx.AsyncClient(
            base_url=self.url,
            headers={"Authorization": f"Bearer {self._secret}"},
            timeout=httpx.Timeout(timeout, connect=10),
            transport=self._transport,
            trust_env=False,
        )

    async def run(self, request: ClaudeRequest) -> ClaudeResult:
        # Room for two attempts plus waiting for a free slot on the runner.
        try:
            async with self._client(request.timeout_seconds * 3 + 60) as client:
                response = await client.post("/run", json=request.model_dump(mode="json"))
            if response.status_code != 200:
                raise _error_from(response)
            return ClaudeResult.model_validate(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            raise claude_error("claude_runner_unreachable", detail=type(exc).__name__) from exc

    async def status(self) -> RunnerStatus:
        try:
            async with self._client(45) as client:
                response = await client.get("/status")
            response.raise_for_status()
            return RunnerStatus.model_validate(response.json())
        except (httpx.HTTPError, ValueError):
            return RunnerStatus(error="The Claude runner is unreachable")


def local_runner(config: ClaudeConfig) -> LocalRunner:
    """One per setting set, so the concurrency limit is process-wide."""
    key = (
        config.command,
        config.config_dir,
        config.auth_mode,
        config.concurrency,
        config.checkout_dir or default_checkout_dir(),
    )
    if key not in _local:
        _local[key] = LocalRunner(*key)
    return _local[key]


def get_runner(config: ClaudeConfig) -> Runner:
    if config.runner_url:
        return RemoteRunner(config.runner_url, os.environ.get("MIRA_RUNNER_SECRET", ""))
    return local_runner(config)
