"""Poll sources and persist KPI snapshots.

The runner does not interpret absence: a failed fetch is logged as a failed
``fetch_run`` and the 15-minute bucket is left empty (a gap), never filled.
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from better_ride.db import Store
from better_ride.kpi import compute_kpis
from better_ride.logging_setup import get_logger
from better_ride.model import FetchResult, Trip
from better_ride.sources.base import Source, SourceError, safe_error_text

log = get_logger(__name__)


# Default retention of the day memory in days (13 weeks, decision 2026-12-09).
TRIP_DAY_RETENTION_DAYS = 91


def _with_day_memory(store: Store, result: FetchResult, observed_at: datetime) -> list[Trip]:
    """Store the day records and mark trips that already had a delay that day.

    ``ever_predicted`` then means "had a delay at some poll of this service
    day", which ``NEVER_PREDICTED`` in :mod:`better_ride.kpi` relies on.
    """
    store.upsert_trip_days(result.key, result.day_records, observed_at=observed_at)
    wanted = {(t.service_day, t.journey_ref) for t in result.trips if t.service_day and t.journey_ref}
    predicted = store.predicted_journeys(result.key, sorted(wanted))
    return [
        replace(t, ever_predicted=True)
        if not t.ever_predicted and (t.service_day, t.journey_ref) in predicted
        else t
        for t in result.trips
    ]


def _record_failure(store: Store, source: Source, *, started: float, error: str) -> None:
    """Record a failed poll; if even that fails (database down), only log it."""
    duration_ms = int((time.monotonic() - started) * 1000)
    try:
        store.record_fetch(
            source.key, observed_at=datetime.now(UTC), ok=False, duration_ms=duration_ms, error=error
        )
    except Exception as exc:  # broad on purpose: must not stop the collector (logged)
        log.error("could not record failed poll for %s: %s", source.key, safe_error_text(exc))


def poll_once(
    source: Source,
    store: Store,
    *,
    today: date | None = None,
    retention_days: int = TRIP_DAY_RETENTION_DAYS,
) -> bool:
    """Poll one source once; persist on success. Returns whether it succeeded.

    Never raises: an expected source failure (:class:`SourceError`) and any
    unexpected error (a bug, a missing table, the database down) are recorded
    as a failed poll, so the bucket stays a gap and the other sources go on
    (incident 2026-12-09).
    """
    started = time.monotonic()
    try:
        return _poll(source, store, started=started, today=today, retention_days=retention_days)
    except SourceError as exc:
        log.warning("fetch failed for %s: %s", source.key, exc)
        _record_failure(store, source, started=started, error=str(exc))
    except Exception as exc:  # broad on purpose: one source must not stop the others (recorded)
        error = safe_error_text(exc)
        log.error("poll failed for %s: %s", source.key, error)
        _record_failure(store, source, started=started, error=error)
    return False


def _poll(source: Source, store: Store, *, started: float, today: date | None, retention_days: int) -> bool:
    result = source.fetch()
    duration_ms = int((time.monotonic() - started) * 1000)
    observed_at = result.observed_at or datetime.now(UTC)
    trips = result.trips
    if result.day_records:
        trips = _with_day_memory(store, result, observed_at)
        cutoff = (today or observed_at.date()) - timedelta(days=retention_days)
        pruned = store.prune_trip_days(older_than=cutoff)
        if pruned:
            log.info("day memory: %d row(s) older than %s removed", pruned, cutoff.isoformat())
    kpis = compute_kpis(trips)
    store.record_fetch(
        source.key,
        observed_at=observed_at,
        ok=True,
        row_count=len(trips),
        row_limit=result.row_limit,
        limit_hit=result.limit_hit,
        duration_ms=duration_ms,
    )
    bucket = store.write_kpis(source.key, kpis, observed_at=observed_at, limit_hit=result.limit_hit)
    log.info(
        "polled %s: %d trips, bucket %s%s",
        source.key,
        len(trips),
        bucket.isoformat(),
        " [row limit hit]" if result.limit_hit else "",
    )
    return True


class Collector:
    """Runs a set of sources, each on its own interval, in one loop."""

    def __init__(self, store: Store, *, retention_days: int = TRIP_DAY_RETENTION_DAYS) -> None:
        self._store = store
        self._retention_days = retention_days
        self._sources: list[tuple[Source, float, float]] = []  # (source, interval_s, next_due)

    def add(self, source: Source, *, interval_seconds: float) -> None:
        if source.enabled:
            self._sources.append((source, interval_seconds, 0.0))

    def run_once(self) -> None:
        """Poll every source that is due now."""
        now = time.monotonic()
        for index, (source, interval, due) in enumerate(self._sources):
            if now >= due:
                poll_once(source, self._store, retention_days=self._retention_days)
                self._sources[index] = (source, interval, now + interval)

    def run_forever(self, *, tick_seconds: float = 1.0) -> None:  # pragma: no cover - loop
        log.info("collector starting with %d source(s)", len(self._sources))
        while True:
            self.run_once()
            time.sleep(tick_seconds)
