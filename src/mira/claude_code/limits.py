"""Recognise the CLI's usage-limit messages and work out when they reset."""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

DEFAULT_WAIT_SECONDS = 30 * 60
# No plan limit is longer than a week; anything further off is a misread.
MAX_WAIT_SECONDS = 8 * 24 * 3600

_LIMIT = re.compile(
    r"you['’]ve (?:hit|reached) your (?:(?:session|weekly|opus|sonnet|fable|usage|\d+-hour) )?limit"
    r"|your (?:session|weekly|opus|sonnet) limit resets",
    re.IGNORECASE,
)

_RESET = re.compile(
    r"\bresets(?:\s+at)?\s+"
    r"(?:(?P<weekday>mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+"
    r"|(?P<month>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<day>\d{1,2}),?\s*)?"
    r"(?:at\s+)?"
    r"(?:(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?(?:\s*(?P<ampm>am|pm))?)?"
    r"(?:\s*\((?P<zone>[^)]+)\)|\s+(?P<utc>UTC))?",
    re.IGNORECASE,
)

_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def is_usage_limit(text: str) -> bool:
    return bool(_LIMIT.search(text))


def _zone(name: str | None) -> tzinfo | None:
    if not name:
        return None
    try:
        return ZoneInfo(name.strip())
    except Exception:  # unknown name or no tz database: fall back to local time
        return None


def _epoch_after(moment: datetime, now: float) -> float | None:
    """The first of the wall time's two instants (DST fall back) after ``now``."""
    for fold in (0, 1):
        if (epoch := moment.replace(fold=fold).timestamp()) > now:
            return epoch
    return None


def parse_reset(text: str, now: float) -> float | None:
    """Epoch of the next moment matching the message's "resets ..." part."""
    match = _RESET.search(text)
    if not match:
        return None
    hour_text, minute_text = match["hour"], match["minute"]
    ampm = (match["ampm"] or "").lower()
    if hour_text is None:
        if not match["month"]:
            return None
        hour = 0
    else:
        hour = int(hour_text)
        if not (ampm or minute_text or match["month"]):
            return None
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    minute = int(minute_text or 0)
    if hour > 23 or minute > 59:
        return None

    zone = _zone("UTC" if match["utc"] else match["zone"])
    base = datetime.fromtimestamp(now, zone)
    candidate = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    try:
        if match["month"]:
            month = _MONTHS.index(match["month"].lower()) + 1
            candidate = candidate.replace(month=month, day=int(match["day"]))
            if _epoch_after(candidate, now) is None:
                candidate = candidate.replace(year=candidate.year + 1)
        elif match["weekday"]:
            ahead = (_WEEKDAYS.index(match["weekday"].lower()) - base.weekday()) % 7
            candidate += timedelta(days=ahead)
            if _epoch_after(candidate, now) is None:
                candidate += timedelta(days=7)
        elif _epoch_after(candidate, now) is None:
            candidate += timedelta(days=1)
    except ValueError:
        return None
    return _epoch_after(candidate, now)


def reset_time(text: str, now: float | None = None) -> float:
    now = time.time() if now is None else now
    parsed = parse_reset(text, now)
    if parsed is None or parsed - now > MAX_WAIT_SECONDS:
        return now + DEFAULT_WAIT_SECONDS
    return parsed
