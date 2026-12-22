"""Build Claude errors from catalog codes, identically on both sides of the runner."""

from __future__ import annotations

from mira.exceptions import LLMError, NonRetriableLLMError, UsageLimitError
from mira.redact import redact

# Transient failures worth one more attempt.
RETRY_CODES = frozenset({"claude_rate_limited", "claude_malformed_output", "claude_schema_failed"})

_DETAIL_LIMIT = 500


def trim_detail(text: str) -> str:
    # Redact before trimming so a cut token cannot slip past the pattern.
    return redact(" ".join(text.split()))[-_DETAIL_LIMIT:]


def claude_error(code: str, *, resets_at: float | None = None, **params: object) -> LLMError:
    """The exception class depends only on the code; ``params`` travel over HTTP."""
    for key in ("detail", "message"):
        if key in params:
            params[key] = trim_detail(str(params[key]))
    error: LLMError
    if code == "claude_usage_limit":
        error = UsageLimitError(code, resets_at=float(resets_at or 0), **params)
    elif code in RETRY_CODES:
        error = LLMError(code, **params)
    else:
        error = NonRetriableLLMError(code, **params)
    error.params = params  # type: ignore[attr-defined]
    return error
