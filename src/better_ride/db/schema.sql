-- better-ride database schema.
-- Multi-tenant from the start: every row is keyed by the two independent
-- dimensions context (hrt1, hrt2, ...) and system_id (the logical collector
-- data room), plus the source. This mirrors oepnvpulse and avoids a later
-- schema rebuild.

CREATE TABLE IF NOT EXISTS fetch_run (
    id          BIGINT GENERATED ALWAYS AS IDENTITY,
    observed_at TIMESTAMPTZ NOT NULL,
    context     TEXT        NOT NULL,
    system_id   TEXT        NOT NULL,
    source      TEXT        NOT NULL,
    ok          BOOLEAN     NOT NULL,
    row_count   INTEGER,
    row_limit   INTEGER,
    limit_hit   BOOLEAN     NOT NULL DEFAULT FALSE,
    duration_ms INTEGER,
    error       TEXT,
    PRIMARY KEY (id)
);

CREATE INDEX IF NOT EXISTS fetch_run_lookup
    ON fetch_run (context, system_id, source, observed_at DESC);

-- One row per (15-minute bucket, dimension, metric). The last *successful*
-- fetch within a bucket wins (upsert). Failed buckets simply have no row and
-- stay a gap -- they are never interpolated.
CREATE TABLE IF NOT EXISTS kpi_snapshot (
    bucket     TIMESTAMPTZ NOT NULL,   -- truncated to 15 minutes, UTC
    context    TEXT        NOT NULL,
    system_id  TEXT        NOT NULL,
    source     TEXT        NOT NULL,
    metric     TEXT        NOT NULL,
    value      INTEGER     NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL,  -- the exact fetch time behind this bucket
    limit_hit  BOOLEAN     NOT NULL DEFAULT FALSE,
    PRIMARY KEY (bucket, context, system_id, source, metric)
);

CREATE INDEX IF NOT EXISTS kpi_snapshot_series
    ON kpi_snapshot (context, system_id, source, metric, bucket);
