"""Clean text written by Claude before it is posted or stored."""

from __future__ import annotations

import re
from typing import Any

from mira.redact import redact

# Values that are code or identifiers, where an inserted character would break them.
_CODE_KEYS = frozenset(
    {
        "path",
        "file",
        "existing_code",
        "suggestion",
        "agent_prompt",
        "sequence_diagram",
        "name",
        "signature",
    }
)
_FENCE_LINE = re.compile(r"(?m)^ {0,3}(?:```|~~~)")
# Only closed blocks and spans count as code; anything doubtful is treated as prose.
_CODE = re.compile(
    r"(?ms)(^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?^ {0,3}(?P=fence)[`~]*[ \t]*$"
    r"|(?<![`\\])(?P<tick>`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)(?P=tick)(?!`))"
)
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_MENTION = re.compile(r"(?<![A-Za-z0-9_.])@(?=[A-Za-z0-9])")


def _prose(text: str) -> str:
    previous = None
    while previous != text:
        previous, text = text, _COMMENT.sub("", text)
    # An unclosed comment would hide the rest of the posted text.
    text = text.replace("<!--", "&lt;!--")
    # A zero-width space stops both the notification and other bots' matching.
    return _MENTION.sub("@\u200b", text)


def clean_text(text: str) -> str:
    """Redact credentials; outside code, drop HTML comments and defuse @mentions."""
    text = redact(text)
    parts: list[str] = []
    end = 0
    for match in _CODE.finditer(text):
        parts.append(_prose(text[end : match.start()]))
        parts.append(match.group(0))
        end = match.end()
    parts.append(_prose(text[end:]))
    return "".join(parts)


def clean_value(value: Any, key: str = "") -> Any:
    """``clean_text`` over every string of a structured answer."""
    if isinstance(value, str):
        # A fence inside a code value would break out of the block it is posted in.
        if key in _CODE_KEYS and not _FENCE_LINE.search(value):
            return redact(value)
        return clean_text(value)
    if isinstance(value, dict):
        return {k: clean_value(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [clean_value(v, key) for v in value]
    return value
