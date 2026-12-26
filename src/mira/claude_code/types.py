"""Shared types between the review server and the Claude Code runner."""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

AuthMode = Literal["subscription", "api_key"]


class ClaudeUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # The CLI's own list-price estimate, not a bill.
    cost_usd: float = 0.0

    def add(self, other: ClaudeUsage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.cost_usd += other.cost_usd


class ClaudeRequest(BaseModel):
    """One `claude -p` run. `checkout` set means read-only repository access."""

    prompt: str
    system_prompt: str = ""
    model: str = ""
    effort: str | None = None
    json_schema: dict[str, Any] | None = None
    checkout: str | None = None
    max_turns: int = Field(default=6, ge=1, le=200)
    timeout_seconds: int = Field(default=900, gt=0, le=7200)
    # What the caller's subscription rule assumed; a runner set up otherwise refuses.
    auth_mode: AuthMode | None = None


class ClaudeResult(BaseModel):
    text: str = ""
    structured: Any = None
    usage: ClaudeUsage = Field(default_factory=ClaudeUsage)
    # Tool calls plus one. Not what max_turns limits, which counts model replies,
    # so it can be higher than the limit.
    num_turns: int = 0
    duration_ms: int = 0
    # The model that wrote most of the answer, as the CLI reports it.
    model: str = ""


class RunnerStatus(BaseModel):
    """Only these fields may leave the runner; never account or token data."""

    installed: bool = False
    version: str = ""
    logged_in: bool = False
    auth_method: str = "none"
    auth_mode: AuthMode = "subscription"
    error: str = ""


class Runner(Protocol):
    async def run(self, request: ClaudeRequest) -> ClaudeResult: ...

    async def status(self) -> RunnerStatus: ...
