"""The one place that strips credential-shaped text before it is stored or shown."""

from __future__ import annotations

import re

_PATTERNS = (
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]+|\bsk-[A-Za-z0-9_\-]{20,}"), "[redacted]"),
    (re.compile(r"(?:gh[a-z]_|github_pat_)[A-Za-z0-9_]+"), "[redacted]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[redacted]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]+"), "Bearer [redacted]"),
    # The lookbehind keeps a very long word from being rescanned at every position.
    (
        re.compile(r"(?<![a-zA-Z0-9+.\-])([a-zA-Z][a-zA-Z0-9+.\-]*://)[^/\s@'\"]+@"),
        r"\1[redacted]@",
    ),
    # Also without a scheme, as git prints it.
    (re.compile(r"x-access-token:(?!\[)[^@\s'\"]+@"), "x-access-token:[redacted]@"),
)


def redact(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
