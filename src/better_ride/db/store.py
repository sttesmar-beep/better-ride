"""Persistence layer: fetch-run log and 15-minute KPI snapshots.

Every statement is parameterized. The schema is applied idempotently from
``schema.sql`` so a fresh database is ready after one ``init_schema()`` call.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from importlib import resources

import psycopg
from psycopg import Connection
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from better_ride.kpi import Metric
from better_ride.model import SourceKey

BUCKET_MINUTES = 15


def bucket_15min(moment: datetime) -> datetime:
    """Truncate a timestamp down to its 15-minute bucket, in UTC."""
    moment = moment.astimezone(UTC)
    discard = (moment.minute % BUCKET_MINUTES) * 60 + moment.second
    return (moment - timedelta(seconds=discard)).replace(microsecond=0)


def check_connection(database_url: str, *, timeout_seconds: int = 5) -> str | None:
    """Try one direct connection. Return ``None`` if it works, else a short reason.

    Used before starting the pool, which would otherwise retry silently for
    30 s. The password is stripped from the reason, just in case a driver
    message ever echoes it.
    """
    try:
        with psycopg.connect(database_url, connect_timeout=timeout_seconds):
            return None
    except psycopg.OperationalError as exc:
        reason = " ".join(str(exc).split())
        try:
            password = conninfo_to_dict(database_url).get("password")
        except psycopg.ProgrammingError:
            password = None
        if password:
            reason = reason.replace(str(password), "***")
        return reason


def _schema_sql() -> str:
    return resources.files("better_ride.db").joinpath("schema.sql").read_text(encoding="utf-8")


def _migrations_sql() -> str:
    return resources.files("better_ride.db").joinpath("migrations.sql").read_text(encoding="utf-8")


class Store:
    """Thin wrapper around a psycopg connection pool."""

    def __init__(self, database_url: str, *, min_size: int = 1, max_size: int = 4) -> None:
        # Typed pool: rows come back as dicts, so row["metric"] type-checks.
        self._pool: ConnectionPool[Connection[DictRow]] = ConnectionPool(
            database_url,
            connection_class=Connection[DictRow],
            kwargs={"row_factory": dict_row},
            min_size=min_size,
            max_size=max_size,
            open=False,
        )

    def open(self) -> None:
        self._pool.open()

    def close(self) -> None:
        self._pool.close()

    def init_schema(self) -> None:
        """Create tables and apply data migrations, in one transaction (idempotent)."""
        with self._pool.connection() as conn:
            conn.execute(_schema_sql())
            conn.execute(_migrations_sql())
            conn.commit()

    def record_fetch(
        self,
        key: SourceKey,
        *,
        observed_at: datetime,
        ok: bool,
        row_count: int | None = None,
        row_limit: int | None = None,
        limit_hit: bool = False,
        duration_ms: int | None = None,
        error: str | None = None,
    ) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO fetch_run
                    (observed_at, context, system_id, source, ok,
                     row_count, row_limit, limit_hit, duration_ms, error)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    observed_at,
                    key.context,
                    key.system_id,
                    key.source,
                    ok,
                    row_count,
                    row_limit,
                    limit_hit,
                    duration_ms,
                    error,
                ),
            )
            conn.commit()

    def write_kpis(
        self,
        key: SourceKey,
        kpis: Mapping[Metric, int],
        *,
        observed_at: datetime,
        limit_hit: bool = False,
    ) -> datetime:
        """Upsert KPIs into their 15-minute bucket (last successful wins)."""
        bucket = bucket_15min(observed_at)
        rows = [
            (bucket, key.context, key.system_id, key.source, str(metric), value, observed_at, limit_hit)
            for metric, value in kpis.items()
        ]
        with self._pool.connection() as conn:
            conn.cursor().executemany(
                """
                INSERT INTO kpi_snapshot
                    (bucket, context, system_id, source, metric, value, observed_at, limit_hit)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (bucket, context, system_id, source, metric)
                DO UPDATE SET value = EXCLUDED.value,
                              observed_at = EXCLUDED.observed_at,
                              limit_hit = EXCLUDED.limit_hit
                WHERE EXCLUDED.observed_at >= kpi_snapshot.observed_at
                """,
                rows,
            )
            conn.commit()
        return bucket

    def latest_kpis(self, key: SourceKey) -> dict[str, int]:
        """Most recent stored value per metric for one source."""
        with self._pool.connection() as conn:
            result = conn.execute(
                """
                SELECT DISTINCT ON (metric) metric, value
                FROM kpi_snapshot
                WHERE context = %s AND system_id = %s AND source = %s
                ORDER BY metric, bucket DESC
                """,
                (key.context, key.system_id, key.source),
            ).fetchall()
        return {row["metric"]: row["value"] for row in result}

    def history(self, key: SourceKey, metric: Metric, *, since: datetime) -> list[tuple[datetime, int]]:
        """Ordered (bucket, value) series for one metric since a time."""
        with self._pool.connection() as conn:
            result = conn.execute(
                """
                SELECT bucket, value
                FROM kpi_snapshot
                WHERE context = %s AND system_id = %s AND source = %s
                  AND metric = %s AND bucket >= %s
                ORDER BY bucket
                """,
                (key.context, key.system_id, key.source, str(metric), since),
            ).fetchall()
        return [(row["bucket"], row["value"]) for row in result]

    def known_sources(self) -> Sequence[SourceKey]:
        """Distinct (context, system_id, source) seen in the snapshot table."""
        with self._pool.connection() as conn:
            result = conn.execute(
                """
                SELECT DISTINCT context, system_id, source
                FROM kpi_snapshot
                ORDER BY context, system_id, source
                """
            ).fetchall()
        return [SourceKey(r["context"], r["system_id"], r["source"]) for r in result]
