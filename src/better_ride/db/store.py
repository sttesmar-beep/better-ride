"""Persistence layer: fetch-run log and 15-minute KPI snapshots.

Every statement is parameterized. The schema is applied idempotently from
``schema.sql`` so a fresh database is ready after one ``init_schema()`` call.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from importlib import resources
from typing import Any

import psycopg
from psycopg import Connection
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from better_ride.blacklist import NO_OPERATOR, BlacklistRule, like_pattern
from better_ride.itcs_sources import MAX_ID_LENGTH, SourceEntry
from better_ride.kpi import ALWAYS_ZERO_MIN_SIGHTINGS, Metric, TripDayProfile
from better_ride.model import SourceKey, TripDayRecord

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


# Fixed groupings for trip_day_profiles: name -> SQL expression (never user input).
# Journey operator and line as the blacklist sees them (trimmed; no operator = NO_OPERATOR).
assert "'" not in NO_OPERATOR
_TRIP_OPERATOR = f"COALESCE(NULLIF(btrim(op_full), ''), '{NO_OPERATOR}')"
_TRIP_LINE = "COALESCE(btrim(line), '')"


def _rule_matches(operator: str, line: str) -> str:
    """SQL: rule ``b`` hides a journey with this operator and line (see better_ride.blacklist)."""
    return f"""b.operator IN ('', {operator})
        AND (b.line_pattern = ''
             OR (NOT b.is_pattern AND b.line_pattern = {line})
             OR (b.is_pattern AND lower({line}) LIKE b.like_pattern ESCAPE '\\'))"""


def _source_in(quelle: str) -> str:
    """SQL: source ``s`` takes part in a journey with this ``quelle`` (``"70;95"``)."""
    return f"s.source_id = ANY (SELECT btrim(part) FROM unnest(string_to_array({quelle}, ';')) AS part)"


_BY_RULE = f"EXISTS (SELECT 1 FROM blacklist_rule b WHERE {_rule_matches(_TRIP_OPERATOR, _TRIP_LINE)})"
_BY_SOURCE = f"EXISTS (SELECT 1 FROM itcs_source s WHERE s.excluded AND {_source_in('quelle')})"
# SQL: the trip_day row is hidden by a blacklist rule or an excluded ITCS source. Fixed text, no values.
_BLACKLISTED = f"({_BY_RULE} OR {_BY_SOURCE})"


def _hide(hide_blacklisted: bool) -> str:
    return f"AND NOT {_BLACKLISTED}" if hide_blacklisted else ""


_PROFILE_GROUPINGS = {
    "line": "NULLIF(btrim(line), '')",
    "quelle": "NULLIF(btrim(quelle), '')",
    "service_day": "service_day",
}

# Tables the application needs; created by ``init-db`` (schema.sql).
EXPECTED_TABLES = (
    "fetch_run",
    "kpi_snapshot",
    "trip_day",
    "operator_blacklist",
    "blacklist_rule",
    "itcs_source",
)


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

    def missing_tables(self) -> list[str]:
        """Expected tables that do not exist yet (``init-db`` not run after an update)."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT table_name FROM information_schema.tables
                WHERE table_schema = current_schema() AND table_name = ANY(%s)
                """,
                (list(EXPECTED_TABLES),),
            ).fetchall()
        present = {row["table_name"] for row in rows}
        return [t for t in EXPECTED_TABLES if t not in present]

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

    def latest_kpi_bucket(self, key: SourceKey) -> datetime | None:
        """Time bucket of the newest stored KPI values for one source."""
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                SELECT max(bucket) AS bucket FROM kpi_snapshot
                WHERE context = %s AND system_id = %s AND source = %s
                """,
                (key.context, key.system_id, key.source),
            ).fetchone()
        return row["bucket"] if row else None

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

    # --- day memory (trip_day) ---

    def upsert_trip_days(
        self, key: SourceKey, records: Sequence[TripDayRecord], *, observed_at: datetime
    ) -> None:
        """Fold one poll's day records into the day memory.

        A poll counts once per journey: writing the same poll twice, or an
        older poll arriving late, changes nothing (``last_seen`` guard).
        Master data (line, operator, info_EV, stops) follows the latest poll.
        """
        if not records:
            return
        rows = [
            (
                key.context,
                key.system_id,
                key.source,
                r.service_day,
                r.journey_key,
                r.fid,
                r.line,
                r.product,
                r.quelle,
                r.info_ev,
                r.op_short,
                r.op_full,
                r.first_stop_no,
                r.first_stop_name,
                r.first_departure,
                r.last_stop_no,
                r.last_stop_name,
                r.last_arrival,
                r.is_extra,
                r.has_vdv,
                r.min_delay,
                r.max_delay,
                1 if r.max_delay is not None else 0,
                observed_at,
                observed_at,
                r.first_departure_date,
                r.last_arrival_date,
                r.op_long,
            )
            for r in records
        ]
        with self._pool.connection() as conn:
            conn.cursor().executemany(
                """
                INSERT INTO trip_day AS t
                    (context, system_id, source, service_day, journey_key, fid, line, product,
                     quelle, info_ev, op_short, op_full, first_stop_no, first_stop_name,
                     first_departure, last_stop_no, last_stop_name, last_arrival, is_extra,
                     has_vdv, min_delay, max_delay, sightings, sightings_with_delay,
                     first_seen, last_seen, first_departure_date, last_arrival_date, op_long)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, 1, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (context, system_id, source, service_day, journey_key)
                DO UPDATE SET
                    fid = EXCLUDED.fid,
                    line = EXCLUDED.line,
                    product = EXCLUDED.product,
                    quelle = EXCLUDED.quelle,
                    info_ev = EXCLUDED.info_ev,
                    op_short = EXCLUDED.op_short,
                    op_full = EXCLUDED.op_full,
                    first_stop_no = EXCLUDED.first_stop_no,
                    first_stop_name = EXCLUDED.first_stop_name,
                    first_departure = EXCLUDED.first_departure,
                    last_stop_no = EXCLUDED.last_stop_no,
                    last_stop_name = EXCLUDED.last_stop_name,
                    last_arrival = EXCLUDED.last_arrival,
                    first_departure_date = EXCLUDED.first_departure_date,
                    last_arrival_date = EXCLUDED.last_arrival_date,
                    op_long = EXCLUDED.op_long,
                    is_extra = EXCLUDED.is_extra,
                    has_vdv = t.has_vdv OR EXCLUDED.has_vdv,
                    min_delay = LEAST(t.min_delay, EXCLUDED.min_delay),
                    max_delay = GREATEST(t.max_delay, EXCLUDED.max_delay),
                    sightings = t.sightings + 1,
                    sightings_with_delay = t.sightings_with_delay + EXCLUDED.sightings_with_delay,
                    last_seen = EXCLUDED.last_seen
                WHERE EXCLUDED.last_seen > t.last_seen
                """,
                rows,
            )
            conn.commit()

    def get_trip_day(self, key: SourceKey, service_day: date, journey_key: str) -> dict[str, Any] | None:
        """One day-memory row, or ``None``."""
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM trip_day
                WHERE context = %s AND system_id = %s AND source = %s
                  AND service_day = %s AND journey_key = %s
                """,
                (key.context, key.system_id, key.source, service_day, journey_key),
            ).fetchone()
        return dict(row) if row is not None else None

    def predicted_journeys(
        self, key: SourceKey, journeys: Iterable[tuple[date, str]]
    ) -> set[tuple[date, str]]:
        """Which of the given (service day, journey key) ever had a delay that day."""
        wanted = list(journeys)
        if not wanted:
            return set()
        with self._pool.connection() as conn:
            result = conn.execute(
                """
                SELECT service_day, journey_key FROM trip_day
                WHERE context = %s AND system_id = %s AND source = %s
                  AND (service_day, journey_key) IN (
                      SELECT * FROM unnest(%s::date[], %s::text[])
                  )
                  AND max_delay IS NOT NULL
                """,
                (
                    key.context,
                    key.system_id,
                    key.source,
                    [d for d, _ in wanted],
                    [j for _, j in wanted],
                ),
            ).fetchall()
        return {(row["service_day"], row["journey_key"]) for row in result}

    def prune_trip_days(self, *, older_than: date) -> int:
        """Delete day memory before ``older_than``. Returns the number of rows deleted."""
        with self._pool.connection() as conn:
            cursor = conn.execute("DELETE FROM trip_day WHERE service_day < %s", (older_than,))
            conn.commit()
            return cursor.rowcount

    def trip_days(self, key: SourceKey, days: Sequence[date]) -> list[dict[str, Any]]:
        """Day-memory rows of one source for the given service days, sorted."""
        if not days:
            return []
        with self._pool.connection() as conn:
            result = conn.execute(
                """
                SELECT * FROM trip_day
                WHERE context = %s AND system_id = %s AND source = %s
                  AND service_day = ANY(%s)
                ORDER BY service_day, journey_key
                """,
                (key.context, key.system_id, key.source, list(days)),
            ).fetchall()
        return [dict(row) for row in result]

    def iter_trip_days(
        self, key: SourceKey, days: Sequence[date], *, chunk: int = 5000
    ) -> Iterator[dict[str, Any]]:
        """Like :meth:`trip_days`, but read in chunks (server-side cursor), for a week of
        several hundred thousand rows. All journeys, no blacklist. Sorted by day, journey key."""
        if not days:
            return
        with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(name="iter_trip_days") as cur,
        ):
            cur.itersize = chunk
            cur.execute(
                """
                SELECT * FROM trip_day
                WHERE context = %s AND system_id = %s AND source = %s
                  AND service_day = ANY(%s)
                ORDER BY service_day, journey_key
                """,
                (key.context, key.system_id, key.source, list(days)),
            )
            for row in cur:
                yield dict(row)

    def poll_coverage(
        self, key: SourceKey, days: Sequence[date], *, interval_seconds: float
    ) -> dict[date, float]:
        """Successful polls per local day (Europe/Berlin) / expected polls, capped at 1.0.

        Days without any successful poll are absent from the result.
        """
        if not days:
            return {}
        expected = 86400 / interval_seconds
        with self._pool.connection() as conn:
            result = conn.execute(
                """
                SELECT (observed_at AT TIME ZONE 'Europe/Berlin')::date AS day, count(*) AS n
                FROM fetch_run
                WHERE context = %s AND system_id = %s AND source = %s AND ok
                  AND (observed_at AT TIME ZONE 'Europe/Berlin')::date = ANY(%s)
                GROUP BY 1
                ORDER BY 1
                """,
                (key.context, key.system_id, key.source, list(days)),
            ).fetchall()
        return {row["day"]: min(1.0, row["n"] / expected) for row in result}

    def latest_runs_since(self, since: datetime) -> dict[SourceKey, dict[str, Any]]:
        """Newest ``fetch_run`` per source at or after ``since``."""
        with self._pool.connection() as conn:
            result = conn.execute(
                """
                SELECT DISTINCT ON (context, system_id, source)
                       context, system_id, source, observed_at, ok, error
                FROM fetch_run
                WHERE observed_at >= %s
                ORDER BY context, system_id, source, observed_at DESC, id DESC
                """,
                (since,),
            ).fetchall()
        return {SourceKey(r["context"], r["system_id"], r["source"]): dict(r) for r in result}

    def service_days(self, key: SourceKey) -> list[tuple[date, int]]:
        """Service days in the day memory with their journey count, newest first."""
        with self._pool.connection() as conn:
            result = conn.execute(
                """
                SELECT service_day, count(*) AS n FROM trip_day
                WHERE context = %s AND system_id = %s AND source = %s
                GROUP BY service_day
                ORDER BY service_day DESC
                """,
                (key.context, key.system_id, key.source),
            ).fetchall()
        return [(row["service_day"], row["n"]) for row in result]

    def trip_day_profiles(
        self,
        key: SourceKey,
        days: Sequence[date],
        *,
        by: Collection[str] = (),
        hide_blacklisted: bool = True,
    ) -> list[TripDayProfile]:
        """Journey-days counted by raw attributes only; rules are applied in ``kpi``.

        Always grouped by operator; ``by`` adds ``line`` and/or ``quelle``.
        Only these fixed names are accepted (no SQL from outside).
        """
        unknown = set(by) - _PROFILE_GROUPINGS.keys()
        if unknown:
            raise ValueError(f"unknown grouping: {sorted(unknown)}")
        if not days:
            return []
        extra = [name for name in _PROFILE_GROUPINGS if name in by]
        columns = "".join(f", {_PROFILE_GROUPINGS[name]} AS {name}" for name in extra)
        positions = ", ".join(str(i) for i in range(1, 8 + len(extra)))
        sql = f"""
            SELECT NULLIF(btrim(op_full), '') AS operator,
                   is_extra,
                   has_vdv,
                   min_delay IS NOT NULL AS has_min,
                   max_delay IS NOT NULL AS has_max,
                   COALESCE(min_delay = 0 AND max_delay = 0, FALSE) AS zero_only,
                   LEAST(sightings, %s) AS sightings{columns},
                   count(*) AS n
            FROM trip_day
            WHERE context = %s AND system_id = %s AND source = %s
              AND service_day = ANY(%s)
              {_hide(hide_blacklisted)}
            GROUP BY {positions}
            ORDER BY {positions}
        """
        with self._pool.connection() as conn:
            result = conn.execute(
                sql, (ALWAYS_ZERO_MIN_SIGHTINGS, key.context, key.system_id, key.source, list(days))
            ).fetchall()
        return [
            TripDayProfile(
                operator=r["operator"],
                is_extra=r["is_extra"],
                has_vdv=r["has_vdv"],
                has_min=r["has_min"],
                has_max=r["has_max"],
                zero_only=r["zero_only"],
                sightings=r["sightings"],
                count=r["n"],
                line=r.get("line"),
                quelle=r.get("quelle"),
                service_day=r.get("service_day"),
            )
            for r in result
        ]

    def search_trip_days(
        self,
        key: SourceKey,
        days: Sequence[date],
        text: str,
        *,
        limit: int = 50_000,
        extra_only: bool = False,
        hide_blacklisted: bool = True,
    ) -> list[dict[str, Any]]:
        """Journey-days whose line, operator, FID, source or stop names contain ``text``.

        Case-insensitive; ``%`` and ``_`` are literal. Sorted by day, operator,
        line, departure, journey key.
        """
        if not days:
            return []
        pattern = "%" + text.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self._pool.connection() as conn:
            result = conn.execute(
                f"""
                SELECT * FROM trip_day
                WHERE context = %s AND system_id = %s AND source = %s
                  AND service_day = ANY(%s)
                  AND concat_ws(' ', line, op_full, fid, quelle, first_stop_name, last_stop_name)
                      ILIKE %s
                  AND (is_extra OR NOT %s)
                  {_hide(hide_blacklisted)}
                ORDER BY service_day, btrim(op_full) NULLS LAST, btrim(line) NULLS LAST,
                         first_departure, journey_key
                LIMIT %s
                """,
                (key.context, key.system_id, key.source, list(days), pattern, extra_only, limit),
            ).fetchall()
        return [dict(row) for row in result]

    # --- stage 4.3: same planned run, data quality ---

    def trip_days_with_shared_schedule(
        self, key: SourceKey, days: Sequence[date], *, hide_blacklisted: bool = True
    ) -> list[dict[str, Any]]:
        """Journey-days whose planned run (line, first stop, departure, last stop) occurs
        more than once on their day. Grouping rules are applied in ``kpi.schedule_groups``.
        Blacklisted journeys neither show up nor count as a second run."""
        if not days:
            return []
        with self._pool.connection() as conn:
            result = conn.execute(
                f"""
                SELECT * FROM (
                    SELECT t.*, count(*) OVER (
                        PARTITION BY service_day, btrim(line), btrim(first_stop_no),
                                     btrim(first_departure), btrim(last_stop_no)
                    ) AS same_run
                    FROM trip_day t
                    WHERE context = %s AND system_id = %s AND source = %s
                      AND service_day = ANY(%s)
                      AND btrim(line) <> '' AND btrim(first_stop_no) <> ''
                      AND btrim(first_departure) <> '' AND btrim(last_stop_no) <> ''
                      {_hide(hide_blacklisted)}
                ) s
                WHERE same_run > 1
                ORDER BY service_day, btrim(line), btrim(first_departure), btrim(first_stop_no),
                         btrim(last_stop_no), journey_key
                """,
                (key.context, key.system_id, key.source, list(days)),
            ).fetchall()
        return [dict(row) for row in result]

    def data_quality(
        self, key: SourceKey, days: Sequence[date], *, hide_blacklisted: bool = True
    ) -> list[dict[str, Any]]:
        """Per day: journeys and how many lack line, operator, FID, source (with VDV) or stops.
        Blacklisted journeys are left out. Raw counts; shares in ``kpi``."""
        if not days:
            return []
        with self._pool.connection() as conn:
            result = conn.execute(
                f"""
                SELECT service_day,
                       count(*) AS trips,
                       count(*) FILTER (WHERE COALESCE(btrim(line), '') = '') AS no_line,
                       count(*) FILTER (WHERE COALESCE(btrim(op_full), '') = '') AS no_operator,
                       count(*) FILTER (WHERE COALESCE(btrim(fid), '') = '') AS no_fid,
                       count(*) FILTER (WHERE has_vdv AND COALESCE(btrim(quelle), '') = '')
                           AS vdv_without_source,
                       count(*) FILTER (WHERE COALESCE(btrim(first_stop_no), '') = ''
                                           OR COALESCE(btrim(last_stop_no), '') = '') AS no_stops
                FROM trip_day
                WHERE context = %s AND system_id = %s AND source = %s
                  AND service_day = ANY(%s)
                  {_hide(hide_blacklisted)}
                GROUP BY service_day
                ORDER BY service_day
                """,
                (key.context, key.system_id, key.source, list(days)),
            ).fetchall()
        return [dict(row) for row in result]

    def fetch_stats(self, key: SourceKey, days: Sequence[date]) -> dict[date, dict[str, int]]:
        """Polls per local day (Europe/Berlin): successful, failed, row limit reached."""
        if not days:
            return {}
        with self._pool.connection() as conn:
            result = conn.execute(
                """
                SELECT (observed_at AT TIME ZONE 'Europe/Berlin')::date AS day,
                       count(*) FILTER (WHERE ok) AS ok,
                       count(*) FILTER (WHERE NOT ok) AS failed,
                       count(*) FILTER (WHERE limit_hit) AS limit_hits
                FROM fetch_run
                WHERE context = %s AND system_id = %s AND source = %s
                  AND (observed_at AT TIME ZONE 'Europe/Berlin')::date = ANY(%s)
                GROUP BY 1
                ORDER BY 1
                """,
                (key.context, key.system_id, key.source, list(days)),
            ).fetchall()
        return {
            r["day"]: {"ok": r["ok"], "failed": r["failed"], "limit_hits": r["limit_hits"]} for r in result
        }

    def fetch_errors(self, key: SourceKey, days: Sequence[date], *, limit: int = 10) -> list[dict[str, Any]]:
        """Most frequent error texts of failed polls on the given local days."""
        if not days:
            return []
        with self._pool.connection() as conn:
            result = conn.execute(
                """
                SELECT COALESCE(error, '') AS error, count(*) AS n, max(observed_at) AS last
                FROM fetch_run
                WHERE context = %s AND system_id = %s AND source = %s AND NOT ok
                  AND (observed_at AT TIME ZONE 'Europe/Berlin')::date = ANY(%s)
                GROUP BY 1
                ORDER BY n DESC, error
                LIMIT %s
                """,
                (key.context, key.system_id, key.source, list(days), limit),
            ).fetchall()
        return [dict(row) for row in result]

    # --- blacklist rules (as in rbl-auswertung) ---

    def blacklist_rules(self) -> list[dict[str, Any]]:
        """Rules in list order: id, operator, line_pattern, comment, created_at."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, operator, line_pattern, comment, created_at
                FROM blacklist_rule ORDER BY position, id
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def blacklist_rule_count(self) -> int:
        with self._pool.connection() as conn:
            row = conn.execute("SELECT count(*) AS n FROM blacklist_rule").fetchone()
        return int(row["n"]) if row else 0

    @staticmethod
    def _rule_values(rule: BlacklistRule) -> tuple[str, str, bool, str | None, str]:
        clean = BlacklistRule(rule.operator.strip(), rule.line_pattern.strip(), rule.comment.strip())
        if not clean.operator and not clean.line_pattern:
            raise ValueError("Regel braucht Betreiber oder Linie/Muster")
        pattern = like_pattern(clean.line_pattern) if clean.is_pattern else None
        return clean.operator, clean.line_pattern, clean.is_pattern, pattern, clean.comment

    def blacklist_add_rule(self, rule: BlacklistRule) -> None:
        """Adds a rule at the end; the same operator and line only update the comment."""
        values = self._rule_values(rule)
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO blacklist_rule
                    (operator, line_pattern, is_pattern, like_pattern, comment, position)
                VALUES (%s, %s, %s, %s, %s,
                        (SELECT COALESCE(max(position), 0) + 1 FROM blacklist_rule))
                ON CONFLICT (operator, line_pattern) DO UPDATE SET comment = EXCLUDED.comment
                """,
                values,
            )
            conn.commit()

    def blacklist_remove_rule(self, rule_id: int) -> bool:
        with self._pool.connection() as conn:
            cursor = conn.execute("DELETE FROM blacklist_rule WHERE id = %s", (rule_id,))
            conn.commit()
            return cursor.rowcount > 0

    def blacklist_replace(self, rules: Sequence[BlacklistRule]) -> None:
        """Replaces the whole list in one transaction (import); keeps the given order."""
        values = [(*self._rule_values(rule), position) for position, rule in enumerate(rules, start=1)]
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM blacklist_rule")
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO blacklist_rule
                        (operator, line_pattern, is_pattern, like_pattern, comment, position)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    values,
                )

    def blacklisted_count(self, key: SourceKey, days: Sequence[date]) -> int:
        """Journey-days on these days hidden by a rule or an excluded source."""
        if not days:
            return 0
        with self._pool.connection() as conn:
            row = conn.execute(
                f"""
                SELECT count(*) AS n FROM trip_day
                WHERE context = %s AND system_id = %s AND source = %s
                  AND service_day = ANY(%s) AND {_BLACKLISTED}
                """,
                (key.context, key.system_id, key.source, list(days)),
            ).fetchone()
        return int(row["n"]) if row else 0

    def blacklist_hits(self, key: SourceKey, days: Sequence[date]) -> dict[int, int]:
        """Journey-days per rule id on these days (a journey can count for several rules).
        Rules without hits are missing."""
        if not days:
            return {}
        with self._pool.connection() as conn:
            result = conn.execute(
                f"""
                WITH trips AS (
                    SELECT {_TRIP_OPERATOR} AS operator, {_TRIP_LINE} AS line, count(*) AS n
                    FROM trip_day
                    WHERE context = %s AND system_id = %s AND source = %s
                      AND service_day = ANY(%s)
                    GROUP BY 1, 2
                )
                SELECT b.id, sum(t.n) AS hits
                FROM blacklist_rule b
                JOIN trips t ON {_rule_matches("t.operator", "t.line")}
                GROUP BY b.id
                ORDER BY b.id
                """,
                (key.context, key.system_id, key.source, list(days)),
            ).fetchall()
        return {int(r["id"]): int(r["hits"]) for r in result}

    # --- ITCS/RBL source list (as in rbl-auswertung) ---

    def itcs_sources(self) -> list[dict[str, Any]]:
        """The whole list in its order: source_id, label, rms_rbl, excluded, created_at."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT source_id, label, rms_rbl, excluded, created_at
                FROM itcs_source ORDER BY position, source_id
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def excluded_source_count(self) -> int:
        with self._pool.connection() as conn:
            row = conn.execute("SELECT count(*) AS n FROM itcs_source WHERE excluded").fetchone()
        return int(row["n"]) if row else 0

    @staticmethod
    def _source_id(source_id: str) -> str:
        clean = source_id.strip()
        if not clean or ";" in clean or len(clean) > MAX_ID_LENGTH:
            raise ValueError("Quellen-ID leer, zu lang oder mit ';'")
        return clean

    def itcs_source_exclude(self, source_id: str, label: str) -> None:
        """Excludes a source; unknown IDs are added at the end. An empty name keeps the known one."""
        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO itcs_source (source_id, label, excluded, position)
                VALUES (%s, %s, TRUE, (SELECT COALESCE(max(position), 0) + 1 FROM itcs_source))
                ON CONFLICT (source_id) DO UPDATE
                SET excluded = TRUE,
                    label = CASE WHEN EXCLUDED.label <> '' THEN EXCLUDED.label ELSE itcs_source.label END
                """,
                (self._source_id(source_id), label.strip()),
            )
            conn.commit()

    def itcs_source_include(self, source_id: str) -> bool:
        """No longer excluded; the entry stays in the list (name, rms-RBL)."""
        with self._pool.connection() as conn:
            cursor = conn.execute(
                "UPDATE itcs_source SET excluded = FALSE WHERE source_id = %s AND excluded", (source_id,)
            )
            conn.commit()
            return cursor.rowcount > 0

    def itcs_sources_replace(self, entries: Sequence[SourceEntry]) -> None:
        """Replaces the whole list in one transaction (import); keeps the given order."""
        values = [
            (self._source_id(e.source_id), e.label.strip(), e.rms_rbl, e.excluded, position)
            for position, e in enumerate(entries, start=1)
        ]
        with self._pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM itcs_source")
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO itcs_source (source_id, label, rms_rbl, excluded, position)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    values,
                )

    def source_exclusion_hits(self, key: SourceKey, days: Sequence[date]) -> dict[str, int]:
        """Journey-days per excluded source on these days (a double delivery counts for each
        excluded source in it). Sources without hits are missing."""
        if not days:
            return {}
        with self._pool.connection() as conn:
            result = conn.execute(
                f"""
                SELECT s.source_id, count(*) AS hits
                FROM trip_day t
                JOIN itcs_source s ON s.excluded AND {_source_in("t.quelle")}
                WHERE t.context = %s AND t.system_id = %s AND t.source = %s
                  AND t.service_day = ANY(%s)
                GROUP BY s.source_id
                ORDER BY s.source_id
                """,
                (key.context, key.system_id, key.source, list(days)),
            ).fetchall()
        return {r["source_id"]: int(r["hits"]) for r in result}
