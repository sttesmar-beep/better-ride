"""The 15-minute bucket truncation (pure, no database)."""

from __future__ import annotations

from datetime import UTC, datetime, timezone

from better_ride.db import bucket_15min


def test_bucket_truncates_down_to_quarter_hour() -> None:
    moment = datetime(2026, 12, 9, 14, 38, 14, 500000, tzinfo=UTC)
    assert bucket_15min(moment) == datetime(2026, 12, 9, 14, 30, 0, tzinfo=UTC)


def test_bucket_edges() -> None:
    for minute, expected in [(0, 0), (14, 0), (15, 15), (29, 15), (45, 45), (59, 45)]:
        moment = datetime(2026, 12, 9, 8, minute, 59, tzinfo=UTC)
        assert bucket_15min(moment).minute == expected


def test_bucket_normalises_timezone_to_utc() -> None:
    from datetime import timedelta

    tz_plus2 = timezone(timedelta(hours=2))
    local = datetime(2026, 12, 9, 16, 38, tzinfo=tz_plus2)  # 14:38 UTC
    assert bucket_15min(local) == datetime(2026, 12, 9, 14, 30, tzinfo=UTC)
