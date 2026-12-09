"""``selfcheck``: check with real data after an update (decision 2026-12-09).

After a restart every enabled source must have polled again. An unexpected
error (bug, missing table) fails the check, an outage of the external source
(SourceError) only warns. Runs against a throwaway Postgres.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from better_ride.db import Store
from better_ride.model import SourceKey
from better_ride.selfcheck import run_selfcheck

DB_URL = os.environ.get("BETTER_RIDE_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not DB_URL, reason="BETTER_RIDE_TEST_DATABASE_URL nicht gesetzt")

EV = SourceKey("hrt1", "hrt2", "ev_report")
HAPI = SourceKey("hapi", "rmv-open-data", "hapi")
SINCE = datetime(2026, 12, 9, 16, 0, tzinfo=UTC)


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
    s.init_schema()
    s.close()


def _check(store: Store, keys: list[SourceKey], wait: float = 0) -> bool:
    return run_selfcheck(store, keys, since=SINCE, wait_seconds=wait, poll_seconds=0.01)


def test_ok_when_every_source_polled_since(store: Store) -> None:
    store.record_fetch(EV, observed_at=SINCE + timedelta(seconds=5), ok=True)
    store.record_fetch(HAPI, observed_at=SINCE + timedelta(seconds=7), ok=True)
    assert _check(store, [EV, HAPI]) is True


def test_fails_when_a_source_did_not_poll(store: Store) -> None:
    store.record_fetch(HAPI, observed_at=SINCE + timedelta(seconds=7), ok=True)
    store.record_fetch(EV, observed_at=SINCE - timedelta(seconds=1), ok=True)  # before the restart
    assert _check(store, [EV, HAPI], wait=0.05) is False


def test_unexpected_error_fails(store: Store) -> None:
    store.record_fetch(HAPI, observed_at=SINCE + timedelta(seconds=7), ok=True)
    store.record_fetch(
        EV, observed_at=SINCE + timedelta(seconds=5), ok=False, error="unexpected UndefinedTable: trip_day"
    )
    assert _check(store, [EV, HAPI]) is False


def test_external_outage_only_warns(store: Store, caplog: pytest.LogCaptureFixture) -> None:
    store.record_fetch(HAPI, observed_at=SINCE + timedelta(seconds=7), ok=True)
    store.record_fetch(EV, observed_at=SINCE + timedelta(seconds=5), ok=False, error="ev_report HTTP 503")
    assert _check(store, [EV, HAPI]) is True
    assert "ev_report HTTP 503" in caplog.text


def test_fails_when_no_source_succeeded(store: Store) -> None:
    store.record_fetch(EV, observed_at=SINCE + timedelta(seconds=5), ok=False, error="ev_report HTTP 503")
    assert _check(store, [EV]) is False


def test_fails_with_incomplete_schema(store: Store) -> None:
    store.record_fetch(EV, observed_at=SINCE + timedelta(seconds=5), ok=True)
    with store._pool.connection() as conn:
        conn.execute("DROP TABLE trip_day")
        conn.commit()
    assert _check(store, [EV]) is False


def test_fails_without_enabled_sources(store: Store) -> None:
    assert _check(store, []) is False


def test_cli_selfcheck(store: Store, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from better_ride.cli import main
    from better_ride.config import ENV_FILE_VAR

    monkeypatch.delenv(ENV_FILE_VAR, raising=False)
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    monkeypatch.setenv("EV_REPORT_URL", "https://example.invalid/ev")
    monkeypatch.delenv("RMV_HAPI_ACCESS_ID", raising=False)  # only ev_report enabled
    since = int(SINCE.timestamp())
    assert main(["selfcheck", "--since", str(since), "--wait", "0"]) == 1
    store.record_fetch(EV, observed_at=SINCE + timedelta(seconds=5), ok=True)
    assert main(["selfcheck", "--since", str(since), "--wait", "0"]) == 0
