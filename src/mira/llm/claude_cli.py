"""Claude Code CLI-backed provider.

Same contract as the other providers: Mira's messages and tool schemas go in,
the JSON strings the OpenAI-compatible provider would return come out. Sign-in
belongs to the CLI; no token is read or sent here.
"""

from __future__ import annotations

import json
import re
from typing import Any

from mira.claude_code.client import get_runner
from mira.claude_code.errors import claude_error
from mira.claude_code.outgoing import clean_text, clean_value
from mira.claude_code.pause import raise_if_paused, set_pause
from mira.claude_code.types import ClaudeRequest, ClaudeResult, ClaudeUsage, Runner
from mira.config import ClaudeConfig, LLMConfig, load_config
from mira.exceptions import LLMError, UsageLimitError
from mira.llm.codex_cli import CodexCLIProvider

_ALIASES = frozenset({"sonnet", "opus", "haiku"})


def claude_model(model: str) -> str:
    """The id the CLI understands, or a clear error before any process starts."""
    name = model.strip().removeprefix("anthropic/")
    if name in _ALIASES:
        return name
    if re.fullmatch(r"claude-[a-z0-9.\-]+(\[1m\])?", name):
        # OpenRouter writes versions with dots, the CLI with dashes.
        return name.replace(".", "-")
    raise claude_error(
        "claude_model_unavailable", model=model, detail="not a Claude model or alias"
    )


def _text(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    return str(content or "")


class ClaudeCLIProvider:
    """LLM provider that shells out to Claude Code (locally or through the runner)."""

    supports_json_mode: bool = True
    supports_tool_calling: bool = False
    supports_temperature: bool = False
    supports_max_tokens: bool = False

    def __init__(
        self,
        config: LLMConfig,
        claude: ClaudeConfig | None = None,
        runner: Runner | None = None,
    ) -> None:
        self.config = config
        self.claude = claude or load_config(use_dashboard=False).claude
        self._runner = runner
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.total_cache_read_tokens = 0
        self.total_cache_write_tokens = 0
        self.total_cost_usd = 0.0
        self.total_calls = 0
        self.total_turns = 0
        self.usage_limit: UsageLimitError | None = None
        # Step of a job to what it used, to see where the tokens go.
        self.steps: dict[str, dict[str, Any]] = {}

    @property
    def usage(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.total_prompt_tokens,
            "completion_tokens": self.total_completion_tokens,
            "total_tokens": self.total_prompt_tokens + self.total_completion_tokens,
            "cost_usd": self.total_cost_usd,
            "cache_read_tokens": self.total_cache_read_tokens,
            "cache_write_tokens": self.total_cache_write_tokens,
            "calls": self.total_calls,
            "turns": self.total_turns,
        }

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4) if text else 0

    def _account(self, usage: ClaudeUsage) -> None:
        self.total_prompt_tokens += (
            usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens
        )
        self.total_completion_tokens += usage.output_tokens
        self.total_cache_read_tokens += usage.cache_read_tokens
        self.total_cache_write_tokens += usage.cache_write_tokens
        self.total_cost_usd += usage.cost_usd
        self.total_calls += 1

    async def _run(
        self, messages: list[dict], instruction: str = "", schema: dict | None = None
    ) -> ClaudeResult:
        system = [_text(m.get("content")) for m in messages if m.get("role") == "system"]
        if instruction:
            system.append(instruction)
        rest = [m for m in messages if m.get("role") != "system"]
        if len(rest) == 1 and rest[0].get("role", "user") == "user":
            prompt = _text(rest[0].get("content"))
        else:
            prompt = "\n\n".join(
                f"### {m.get('role', 'user')}\n{_text(m.get('content'))}" for m in rest
            )
        request = ClaudeRequest(
            prompt=prompt,
            system_prompt="\n\n".join(system),
            model=claude_model(self.config.model),
            # "off" and unset are dropped by the runner.
            effort=self.config.reasoning_effort,
            json_schema=schema,
            timeout_seconds=self.claude.timeout_seconds,
        )
        return await self.send(request)

    def _record(self, step: str, result: ClaudeResult) -> None:
        entry = self.steps.setdefault(
            step, {"calls": 0, "turns": 0, "tokens": 0, "cost_usd": 0.0, "models": []}
        )
        used = result.usage
        entry["calls"] += 1
        entry["turns"] += result.num_turns
        entry["tokens"] += (
            used.input_tokens
            + used.cache_read_tokens
            + used.cache_write_tokens
            + used.output_tokens
        )
        entry["cost_usd"] = round(entry["cost_usd"] + used.cost_usd, 6)
        if result.model and result.model not in entry["models"]:
            entry["models"].append(result.model)

    async def send(self, request: ClaudeRequest, step: str = "other") -> ClaudeResult:
        """Every Claude call: pause check, accounting and cleaning of what comes back."""
        request.auth_mode = self.claude.auth_mode
        try:
            raise_if_paused()
            result = await (self._runner or get_runner(self.claude)).run(request)
        except LLMError as exc:
            # A failed run still used tokens.
            if usage := getattr(exc, "usage", None):
                self._account(usage)
            if isinstance(exc, UsageLimitError):
                self.usage_limit = exc
                set_pause(exc.resets_at, str(getattr(exc, "params", {}).get("message") or exc))
            raise
        self._account(result.usage)
        self.total_turns += result.num_turns
        self._record(step, result)
        result.structured = clean_value(result.structured)
        return result

    async def complete(
        self,
        messages: list[dict[str, str]],
        json_mode: bool = True,
        temperature: float | None = None,
        max_tokens: int | None = None,
        *,
        omit_temperature: bool = False,
    ) -> str:
        instruction = (
            "Return ONLY one valid JSON object. No markdown fences or explanatory text."
            if json_mode
            else ""
        )
        result = await self._run(messages, instruction)
        if not json_mode:
            return clean_text(result.text.strip())
        try:
            found = CodexCLIProvider._extract_json_object(result.text)
            # Cleaned after parsing, so escaped characters cannot slip through.
            return json.dumps(clean_value(json.loads(found)))
        except (LLMError, ValueError) as exc:
            # The safe text of that error holds no model output.
            raise claude_error("claude_malformed_output", detail="no JSON object") from exc

    async def complete_with_tools(
        self,
        messages: list[dict[str, str]],
        tools: list[dict],
        temperature: float | None = None,
        force_tool: str | None = None,
    ) -> str:
        functions = [t.get("function", {}) for t in tools]
        tool = next(
            (f for f in functions if force_tool and f.get("name") == force_tool),
            functions[0] if functions else {},
        )
        name = tool.get("name") or "submit_result"
        instruction = (
            f"Give your answer as the structured output: the arguments of `{name}`. "
            f"{tool.get('description', '')}"
        ).strip()
        result = await self._run(
            messages, instruction, tool.get("parameters") or {"type": "object"}
        )
        return json.dumps(result.structured)

    async def complete_agentic(
        self,
        messages: list,
        tools: list[dict],
        temperature: float | None = None,
    ) -> dict:
        # No incremental tool calls: the caller then performs one forced review.
        return {"content": "", "tool_calls": []}

    async def review(self, messages: list[dict[str, str]], temperature: float | None = None) -> str:
        from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL

        return await self.complete_with_tools(
            messages, tools=[SUBMIT_REVIEW_TOOL], temperature=temperature
        )

    async def walkthrough(self, messages: list[dict[str, str]]) -> str:
        from mira.llm.tool_schemas import SUBMIT_WALKTHROUGH_TOOL

        return await self.complete_with_tools(messages, tools=[SUBMIT_WALKTHROUGH_TOOL])
