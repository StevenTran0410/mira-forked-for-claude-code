"""Clean text written by Claude before it is posted or stored."""

from __future__ import annotations

import html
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
        # Index answers: an inserted character would break scoped package names.
        "imports",
        "source",
        "symbol",
        "target",
    }
)
# Posted outside a fence, so only an ordinary looking one is left as it is.
_NAME_KEYS = _CODE_KEYS - {"existing_code", "suggestion", "agent_prompt", "sequence_diagram"}
_MAX_PROSE = 20_000
_FENCE_LINE = re.compile(r"(?m)^ {0,3}(?:```|~~~)")
# Only closed blocks and one-line spans count as code; anything doubtful is prose.
_CODE = re.compile(
    r"(?ms)(^ {0,3}(?:(?P<ticks>`{3,})[^`\n]*\n.*?^ {0,3}(?P=ticks)`*"
    r"|(?P<tildes>~{3,})[^\n]*\n.*?^ {0,3}(?P=tildes)~*)[ \t]*$"
    r"|(?<![`\\])(?P<tick>`+)(?!`)[^\n]+?(?<!`)(?P=tick)(?!`))"
)
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_MENTION = re.compile(r"(?<![A-Za-z0-9])@(?=[A-Za-z0-9])")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# What a reader's browser fetches without a click, which can carry data out.
_AUTOLOAD = re.compile(
    r"(?i)!(?=\[)|<(?=/?(?:img|image|picture|source|video|audio|track|svg|iframe|frame|object"
    r"|embed|input|link|meta|base|style|script)\b)"
)


def _plain(text: str) -> str:
    """Line ends as Markdown sees them, and no control characters."""
    return _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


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
    text = redact(_plain(text))
    parts: list[str] = []
    end = 0
    for match in _CODE.finditer(text):
        parts.append(_prose(text[end : match.start()]))
        parts.append(match.group(0))
        end = match.end()
    parts.append(_prose(text[end:]))
    # Everywhere: what only looks like code to us must not load or pose as our marker.
    cleaned = _AUTOLOAD.sub(lambda m: m.group(0) + "\u200b", "".join(parts))
    return cleaned.replace("<!-- mira-", "<!\u200b-- mira-")


def clean_value(value: Any, key: str = "") -> Any:
    """``clean_text`` over every string of a structured answer."""
    if isinstance(value, str):
        if key in _CODE_KEYS:
            code = redact(_plain(value))
            # A fence, also an escaped one, would break out of the block it is posted in.
            unsafe = _FENCE_LINE.search(html.unescape(code)) or "<!-- mira-" in code
            if key in _NAME_KEYS:
                unsafe = unsafe or "![" in code or "<" in code
            return clean_text(value) if unsafe else code
        cleaned = clean_text(value)
        return cleaned if len(cleaned) <= _MAX_PROSE else cleaned[:_MAX_PROSE] + "\u2026"
    if isinstance(value, dict):
        return {k: clean_value(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [clean_value(v, key) for v in value]
    return value
