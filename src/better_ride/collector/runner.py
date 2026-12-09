"""Poll sources and persist KPI snapshots.

The runner does not interpret absence: a failed fetch is logged as a failed
``fetch_run`` and the 15-minute bucket is left empty (a gap), never filled.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

from better_ride.db import Store
from better_ride.kpi import compute_kpis
from better_ride.logging_setup import get_logger
from better_ride.sources.base import Source, SourceError

log = get_logger(__name__)


def poll_once(source: Source, store: Store) -> bool:
    """Poll one source once; persist on success. Returns whether it succeeded.

    Never raises for an expected source failure: the failure is recorded so the
    bucket stays a gap, and the caller continues with other sources.
    """
    started = time.monotonic()
    try:
        result = source.fetch()
    except SourceError as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        log.warning("fetch failed for %s: %s", source.key, exc)
        store.record_fetch(
            source.key,
            observed_at=datetime.now(UTC),
            ok=False,
            duration_ms=duration_ms,
            error=str(exc),
        )
        return False

    duration_ms = int((time.monotonic() - started) * 1000)
    observed_at = result.observed_at or datetime.now(UTC)
    kpis = compute_kpis(result.trips)
    store.record_fetch(
        source.key,
        observed_at=observed_at,
        ok=True,
        row_count=len(result.trips),
        row_limit=result.row_limit,
        limit_hit=result.limit_hit,
        duration_ms=duration_ms,
    )
    bucket = store.write_kpis(source.key, kpis, observed_at=observed_at, limit_hit=result.limit_hit)
    log.info(
        "polled %s: %d trips, bucket %s%s",
        source.key,
        len(result.trips),
        bucket.isoformat(),
        " [row limit hit]" if result.limit_hit else "",
    )
    return True


class Collector:
    """Runs a set of sources, each on its own interval, in one loop."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._sources: list[tuple[Source, float, float]] = []  # (source, interval_s, next_due)

    def add(self, source: Source, *, interval_seconds: float) -> None:
        if source.enabled:
            self._sources.append((source, interval_seconds, 0.0))

    def run_forever(self, *, tick_seconds: float = 1.0) -> None:  # pragma: no cover - loop
        log.info("collector starting with %d source(s)", len(self._sources))
        while True:
            now = time.monotonic()
            for index, (source, interval, due) in enumerate(self._sources):
                if now >= due:
                    poll_once(source, self._store)
                    self._sources[index] = (source, interval, now + interval)
            time.sleep(tick_seconds)
