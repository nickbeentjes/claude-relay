"""Timezone-aware UTC time handling.

Every timestamp the relay stores or compares is an aware ``datetime`` in UTC.
Timestamps are never compared as strings: two ISO 8601 strings with different
UTC offsets do not sort in chronological order.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime

Clock = Callable[[], datetime]

# In a URL query string an unescaped "+" decodes to a space, so the offset of
# "2026-03-01T09:00:00+11:00" arrives as " 11:00". Restore the sign only in
# that exact position, directly after a time of day.
_SPACE_BEFORE_OFFSET = re.compile(r"(T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?) (\d{2}:\d{2})$")


def utc_now() -> datetime:
    """Return the current time as an aware UTC datetime."""
    return datetime.now(UTC)


def to_utc(value: datetime) -> datetime:
    """Convert an aware datetime to UTC; refuse naive values."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("naive datetime: a UTC offset is required")
    return value.astimezone(UTC)


def format_timestamp(value: datetime) -> str:
    """Serialise as ISO 8601 in UTC with fixed microsecond precision."""
    return to_utc(value).isoformat(timespec="microseconds")


def parse_timestamp(text: str) -> datetime:
    """Parse an ISO 8601 timestamp that carries a UTC offset, returning UTC.

    Raises ``ValueError`` for malformed input and for timestamps without an
    offset, because guessing a zone for the caller is how comparisons go wrong.
    """
    candidate = _SPACE_BEFORE_OFFSET.sub(r"\1+\2", text.strip())
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ValueError(f"not an ISO 8601 timestamp: {text!r}") from exc
    try:
        return to_utc(parsed)
    except ValueError as exc:
        raise ValueError(
            f"timestamp has no UTC offset: {text!r} (append 'Z' or an offset such as '+00:00')"
        ) from exc
