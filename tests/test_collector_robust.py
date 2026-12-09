"""The collector survives unexpected errors (incident 2026-12-09).

On the server a missing table made every ev_report poll raise, which killed the
whole collector (HAPI too) in a restart loop. Now an unexpected error is
recorded as a failed poll and the other sources keep running. Runs against a
throwaway Postgres (``BETTER_RIDE_TEST_DATABASE_URL``).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, date, datetime

import pytest

from better_ride.collector import Collector, poll_once
from better_ride.db import Store
from better_ride.model import FetchResult, SourceKey, Trip, TripDayRecord
from better_ride.sources.base import Source

DB_URL = os.environ.get("BETTER_RIDE_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not DB_URL, reason="BETTER_RIDE_TEST_DATABASE_URL nicht gesetzt")

EV = SourceKey("hrt1", "hrt2", "ev_report")
HAPI = SourceKey("hapi", "rmv-open-data", "hapi")
DAY = date(2026, 12, 9)


@pytest.fixture
def store() -> Iterator[Store]:
    assert DB_URL is not None
    s = Store(DB_URL)
    s.open()
    s.init_schema()
    with s._pool.connection() as conn:
        conn.execute("TRUNCATE kpi_snapshot, fetch_run, trip_day")
        conn.commit()
    yield s
    s.init_schema()  # recreate tables a test dropped
    s.close()


def _record() -> TripDayRecord:
    return TripDayRecord(
        service_day=DAY,
        journey_key="A#S",
        fid="A#S",
        line="Bus 1",
        product=None,
        quelle=None,
        info_ev=None,
        op_short=None,
        op_full=None,
        first_stop_no=None,
        first_stop_name=None,
        first_departure=None,
        last_stop_no=None,
        last_stop_name=None,
        last_arrival=None,
        is_extra=False,
        has_vdv=True,
        min_delay=1,
        max_delay=1,
    )


class _Source(Source):
    name = "test"

    def __init__(self, key: SourceKey, *, boom: Exception | None = None, day_records: bool = False) -> None:
        super().__init__(key)
        self.boom = boom
        self.day_records = day_records
        self.calls = 0

    def fetch(self) -> FetchResult:
        self.calls += 1
        if self.boom is not None:
            raise self.boom
        trip = Trip(journey_ref="A#S", has_vdv=True, has_prediction=True, delay_minutes=1, service_day=DAY)
        return FetchResult(
            key=self.key,
            trips=[trip],
            day_records=[_record()] if self.day_records else [],
            observed_at=datetime.now(UTC),
        )


def _runs(store: Store) -> list[dict[str, object]]:
    with store._pool.connection() as conn:
        rows = conn.execute("SELECT source, ok, error FROM fetch_run ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def test_missing_table_is_recorded_not_raised(store: Store) -> None:
    with store._pool.connection() as conn:
        conn.execute("DROP TABLE trip_day")
        conn.commit()
    assert poll_once(_Source(EV, day_records=True), store) is False
    (run,) = _runs(store)
    assert run["ok"] is False
    assert "trip_day" in str(run["error"])
    assert store.latest_kpis(EV) == {}  # gap, no half-written bucket


def test_unexpected_fetch_error_is_recorded(store: Store) -> None:
    assert poll_once(_Source(EV, boom=ValueError("kaputt")), store) is False
    (run,) = _runs(store)
    assert run["ok"] is False
    assert run["error"] == "unexpected ValueError: kaputt"


def test_secret_in_unexpected_error_is_redacted(store: Store) -> None:
    boom = RuntimeError("GET https://x.invalid/hapi?accessId=geheim-123&extId=1 failed")
    assert poll_once(_Source(HAPI, boom=boom), store) is False
    (run,) = _runs(store)
    assert "geheim-123" not in str(run["error"])


def test_long_error_is_cut(store: Store) -> None:
    assert poll_once(_Source(EV, boom=RuntimeError("x" * 5000 + "\nzweite Zeile")), store) is False
    (run,) = _runs(store)
    assert len(str(run["error"])) <= 300
    assert "zweite Zeile" not in str(run["error"])


def test_other_source_keeps_running_after_error(store: Store) -> None:
    with store._pool.connection() as conn:
        conn.execute("DROP TABLE trip_day")
        conn.commit()
    broken = _Source(EV, day_records=True)
    healthy = _Source(HAPI)
    collector = Collector(store)
    collector.add(broken, interval_seconds=300)
    collector.add(healthy, interval_seconds=60)
    collector.run_once()
    assert (broken.calls, healthy.calls) == (1, 1)
    assert [(r["source"], r["ok"]) for r in _runs(store)] == [("ev_report", False), ("hapi", True)]


def test_database_down_while_recording_does_not_raise() -> None:
    assert DB_URL is not None
    unreachable = Store(DB_URL)  # never opened: every database call fails
    assert poll_once(_Source(EV, boom=ValueError("kaputt")), unreachable) is False


def test_missing_tables_reported(store: Store) -> None:
    assert store.missing_tables() == []
    with store._pool.connection() as conn:
        conn.execute("DROP TABLE trip_day")
        conn.commit()
    assert store.missing_tables() == ["trip_day"]


def test_collect_refuses_to_start_with_incomplete_schema(store: Store, monkeypatch, caplog) -> None:  # type: ignore[no-untyped-def]
    from better_ride.cli import main
    from better_ride.config import ENV_FILE_VAR

    with store._pool.connection() as conn:
        conn.execute("DROP TABLE trip_day")
        conn.commit()
    monkeypatch.delenv(ENV_FILE_VAR, raising=False)
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    assert main(["collect"]) == 1
    assert "init-db" in caplog.text
    assert "trip_day" in caplog.text
