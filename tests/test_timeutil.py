from __future__ import annotations

from datetime import UTC, datetime

import pytest

from claude_relay.timeutil import format_timestamp, parse_timestamp, to_utc, utc_now


def test_utc_now_is_aware_utc() -> None:
    assert utc_now().utcoffset() == UTC.utcoffset(None)


@pytest.mark.parametrize(
    "text",
    [
        "2026-03-01T11:00:00+11:00",
        "2026-03-01T00:00:00Z",
        "2026-02-28T16:00:00-08:00",
        "2026-03-01T11:00:00 11:00",  # "+" decoded as a space by a query-string parser
    ],
)
def test_parse_normalises_every_offset_to_the_same_instant(text: str) -> None:
    assert parse_timestamp(text) == datetime(2026, 3, 1, tzinfo=UTC)


@pytest.mark.parametrize("text", ["2026-03-01T00:00:00", "2026-03-01 10:00", "yesterday", ""])
def test_parse_rejects_naive_and_malformed_timestamps(text: str) -> None:
    with pytest.raises(ValueError, match="timestamp"):
        parse_timestamp(text)


def test_to_utc_rejects_naive_datetime() -> None:
    with pytest.raises(ValueError, match="naive"):
        to_utc(datetime(2026, 3, 1))  # noqa: DTZ001 - the naive value is the point


def test_format_is_fixed_width_utc() -> None:
    assert format_timestamp(parse_timestamp("2026-03-01T11:00:00+11:00")) == (
        "2026-03-01T00:00:00.000000+00:00"
    )
