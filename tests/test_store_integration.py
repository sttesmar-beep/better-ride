"""Store + collector against a real Postgres.

Skipped unless ``BETTER_RIDE_TEST_DATABASE_URL`` points at a *throwaway*
database: the tests truncate the tables. Never point this at a live database.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from better_ride.collector import poll_once
from better_ride.db import Store
from better_ride.kpi import Metric
from better_ride.model import FetchResult, SourceKey
from better_ride.sources.base import Source, SourceError
from tests.factories import make_trip

DB_URL = os.environ.get("BETTER_RIDE_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not DB_URL, reason="BETTER_RIDE_TEST_DATABASE_URL nicht gesetzt")

KEY_HRT1 = SourceKey("hrt1", "hrt2", "ev_report")
KEY_HRT2 = SourceKey("hrt2", "hrt2", "ev_report")  # same collector room, other context


@pytest.fixture
def store() -> Iterator[Store]:
    assert DB_URL is not None
    s = Store(DB_URL)
    s.open()
    s.init_schema()
    s.init_schema()  # idempotent: second run must not fail
    with s._pool.connection() as conn:
        conn.execute("TRUNCATE kpi_snapshot, fetch_run")
        conn.commit()
    yield s
    s.close()


def _at(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 12, 9, hour, minute, second, tzinfo=UTC)


def test_last_successful_fetch_wins_within_bucket(store: Store) -> None:
    store.write_kpis(KEY_HRT1, {Metric.VISIBLE_TRIPS: 100}, observed_at=_at(14, 31))
    store.write_kpis(KEY_HRT1, {Metric.VISIBLE_TRIPS: 200}, observed_at=_at(14, 38))
    # an older fetch arriving late must NOT overwrite the newer value
    store.write_kpis(KEY_HRT1, {Metric.VISIBLE_TRIPS: 999}, observed_at=_at(14, 33))
    assert store.latest_kpis(KEY_HRT1) == {"visible_trips": 200}


def test_history_is_ordered_and_keeps_gaps(store: Store) -> None:
    store.write_kpis(KEY_HRT1, {Metric.VISIBLE_TRIPS: 3}, observed_at=_at(15, 1))
    store.write_kpis(KEY_HRT1, {Metric.VISIBLE_TRIPS: 1}, observed_at=_at(14, 1))
    # 14:15 and 14:30 buckets intentionally missing -> must stay gaps
    series = store.history(KEY_HRT1, Metric.VISIBLE_TRIPS, since=_at(0, 0))
    assert series == [(_at(14, 0), 1), (_at(15, 0), 3)]


def test_contexts_are_kept_apart(store: Store) -> None:
    store.write_kpis(KEY_HRT1, {Metric.VISIBLE_TRIPS: 10}, observed_at=_at(9, 0))
    store.write_kpis(KEY_HRT2, {Metric.VISIBLE_TRIPS: 20}, observed_at=_at(9, 0))
    assert store.latest_kpis(KEY_HRT1) == {"visible_trips": 10}
    assert store.latest_kpis(KEY_HRT2) == {"visible_trips": 20}
    assert list(store.known_sources()) == [KEY_HRT1, KEY_HRT2]


def test_nasty_strings_are_stored_safely(store: Store) -> None:
    nasty = SourceKey("hrt'1\"; DROP TABLE kpi_snapshot;--", "sys %_ Ü", "hapi")
    store.write_kpis(nasty, {Metric.EXTRA_TRIPS: 7}, observed_at=_at(10, 0))
    assert store.latest_kpis(nasty) == {"extra_trips": 7}
    assert store.latest_kpis(KEY_HRT1) == {}  # table still intact


class _FakeSource(Source):
    name = "fake"

    def __init__(self, key: SourceKey, *, fail: bool) -> None:
        super().__init__(key)
        self._fail = fail

    def fetch(self) -> FetchResult:
        if self._fail:
            raise SourceError("simulated outage")
        trips = [make_trip(delay_minutes=35), make_trip(has_prediction=False, delay_minutes=None)]
        return FetchResult(key=self.key, trips=trips, observed_at=datetime.now(UTC) - timedelta(seconds=1))


def test_poll_success_writes_kpis_and_run(store: Store) -> None:
    assert poll_once(_FakeSource(KEY_HRT1, fail=False), store) is True
    latest = store.latest_kpis(KEY_HRT1)
    assert latest["visible_trips"] == 2
    assert latest["delay_ge_severe"] == 1
    assert latest["without_prediction"] == 1


def test_poll_failure_records_run_but_leaves_gap(store: Store) -> None:
    assert poll_once(_FakeSource(KEY_HRT1, fail=True), store) is False
    assert store.latest_kpis(KEY_HRT1) == {}  # no KPI row -> gap
    with store._pool.connection() as conn:
        row = conn.execute("SELECT ok, error FROM fetch_run ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None
    assert row["ok"] is False
    assert row["error"] == "simulated outage"


# --- migration 2026-12-09: HAPI rows move from hrt1/hrt2 to their own context ---

OLD_HAPI = SourceKey("hrt1", "hrt2", "hapi")
NEW_HAPI = SourceKey("hapi", "rmv-open-data", "hapi")


def test_init_schema_moves_old_hapi_rows(store: Store) -> None:
    store.write_kpis(OLD_HAPI, {Metric.VISIBLE_TRIPS: 600}, observed_at=_at(10, 1))
    store.write_kpis(OLD_HAPI, {Metric.VISIBLE_TRIPS: 650}, observed_at=_at(10, 16))
    store.record_fetch(OLD_HAPI, observed_at=_at(10, 16), ok=True, row_count=650)
    # ev_report under hrt1/hrt2 must stay where it is
    store.write_kpis(KEY_HRT1, {Metric.VISIBLE_TRIPS: 3500}, observed_at=_at(10, 1))

    store.init_schema()

    assert store.latest_kpis(OLD_HAPI) == {}
    assert store.latest_kpis(NEW_HAPI) == {"visible_trips": 650}
    assert [v for _, v in store.history(NEW_HAPI, Metric.VISIBLE_TRIPS, since=_at(0, 0))] == [600, 650]
    assert store.latest_kpis(KEY_HRT1) == {"visible_trips": 3500}
    assert OLD_HAPI not in list(store.known_sources())
    with store._pool.connection() as conn:
        runs = conn.execute(
            "SELECT context, system_id FROM fetch_run WHERE source = %s", ("hapi",)
        ).fetchall()
    assert [(r["context"], r["system_id"]) for r in runs] == [("hapi", "rmv-open-data")]


def test_migration_keeps_newer_row_on_conflict(store: Store) -> None:
    # same bucket under both keys (e.g. new collector already wrote): new key wins
    store.write_kpis(OLD_HAPI, {Metric.VISIBLE_TRIPS: 1}, observed_at=_at(11, 1))
    store.write_kpis(NEW_HAPI, {Metric.VISIBLE_TRIPS: 2}, observed_at=_at(11, 2))
    store.init_schema()
    store.init_schema()  # idempotent
    assert store.latest_kpis(NEW_HAPI) == {"visible_trips": 2}
    assert store.latest_kpis(OLD_HAPI) == {}


def test_latest_kpi_bucket_per_source(store: Store) -> None:
    assert store.latest_kpi_bucket(KEY_HRT1) is None
    store.write_kpis(KEY_HRT1, {Metric.VISIBLE_TRIPS: 1}, observed_at=_at(14, 1))
    store.write_kpis(KEY_HRT1, {Metric.VISIBLE_TRIPS: 2}, observed_at=_at(15, 44))
    store.write_kpis(KEY_HRT2, {Metric.VISIBLE_TRIPS: 3}, observed_at=_at(16, 0))
    assert store.latest_kpi_bucket(KEY_HRT1) == _at(15, 30)
    assert store.latest_kpi_bucket(KEY_HRT2) == _at(16, 0)
