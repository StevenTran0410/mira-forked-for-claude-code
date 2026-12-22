"""One redactor for everything that is stored, logged or published."""

from __future__ import annotations

import logging
import re
import traceback
from typing import Any

# Review prose such as "bearer token": plain words are not a header value.
_WORDS = r"(?![A-Za-z]?[a-z]+(?:[_/\-][A-Za-z]?[a-z]+)*\.?(?![A-Za-z0-9._~+/=\-]))"

_PATTERNS = (
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]+|\bsk-[A-Za-z0-9_\-]{20,}"), "[redacted]"),
    (re.compile(r"(?:gh[a-z]_|github_pat_)[A-Za-z0-9_]+"), "[redacted]"),
    (re.compile(r"(?:glpat-|ATATT)[A-Za-z0-9_\-=]+"), "[redacted]"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[redacted]"),
    (re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"), "[redacted]"),
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*-----|$)"),
        "[redacted]",
    ),
    (re.compile(rf"\b(?i:bearer)\s+{_WORDS}[A-Za-z0-9._~+/=\-]+"), "Bearer [redacted]"),
    (
        re.compile(rf"\b((?i:token|basic))\s+{_WORDS}[A-Za-z0-9._~+/=\-]{{16,}}"),
        r"\1 [redacted]",
    ),
    (
        re.compile(r"(?i)([?&](?:access_token|private_token|token|api_key|key|secret)=)[^&\s'\"]+"),
        r"\1[redacted]",
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9+.\-])([a-zA-Z][a-zA-Z0-9+.\-]*://)[^/\s@'\"]+@"),
        r"\1[redacted]@",
    ),
    (re.compile(r"x-access-token:(?!\[)[^@\s'\"]+@"), "x-access-token:[redacted]@"),
)


def redact(text: str) -> str:
    """Strip credential-shaped substrings."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


_scrubbing_logs = False


def install_log_scrubber() -> None:
    """Exception texts carry credentials, and many call sites log them as they are."""
    global _scrubbing_logs
    if _scrubbing_logs:
        return
    _scrubbing_logs = True
    previous = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        try:
            message = record.getMessage()
            if (clean := redact(message)) != message:
                record.msg, record.args = clean, ()
            if record.exc_info:
                trace = "".join(traceback.format_exception(*record.exc_info)).rstrip()
                if (clean := redact(trace)) != trace:
                    record.exc_info, record.exc_text = None, clean
        except Exception:  # noqa: BLE001 - a bad log call is reported by logging itself
            pass
        return record

    logging.setLogRecordFactory(factory)
