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

-- Day memory: one row per journey and service day (decision 2026-12-09).
-- Folded from every successful poll: smallest/largest delay, sightings, VDV
-- ever seen. Columns mirror the weekly RBL evaluation. Kept for
-- TRIP_DAY_RETENTION_DAYS (default 91), then pruned by the collector.
CREATE TABLE IF NOT EXISTS trip_day (
    context         TEXT        NOT NULL,
    system_id       TEXT        NOT NULL,
    source          TEXT        NOT NULL,
    service_day     DATE        NOT NULL,
    journey_key     TEXT        NOT NULL,  -- FID, or "~" + planned run without FID
    fid             TEXT,
    line            TEXT,
    product         TEXT,
    quelle          TEXT,
    info_ev         TEXT,
    op_short        TEXT,
    op_full         TEXT,
    first_stop_no   TEXT,
    first_stop_name TEXT,
    first_departure TEXT,
    last_stop_no    TEXT,
    last_stop_name  TEXT,
    last_arrival    TEXT,
    is_extra        BOOLEAN     NOT NULL,
    has_vdv         BOOLEAN     NOT NULL,
    min_delay       INTEGER,
    max_delay       INTEGER,
    sightings            INTEGER NOT NULL,
    sightings_with_delay INTEGER NOT NULL,
    first_seen      TIMESTAMPTZ NOT NULL,
    last_seen       TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (context, system_id, source, service_day, journey_key)
);

CREATE INDEX IF NOT EXISTS trip_day_by_day ON trip_day (service_day);

-- Operators hidden from every evaluation (simple blacklist, decision 2026-12-09).
-- Versions and change log follow with the master data (stage 4.4).
CREATE TABLE IF NOT EXISTS operator_blacklist (
    operator   TEXT        PRIMARY KEY,  -- op_full, trimmed
    comment    TEXT        NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Blacklist rules as in rbl-auswertung (decision 2026-12-09); replaces operator_blacklist,
-- which stays only so that the previous version still runs after a rollback.
-- operator '' = every operator, line_pattern '' = every line; never both empty.
-- Rules are applied in SQL by Store (see better_ride.blacklist for the reference).
CREATE TABLE IF NOT EXISTS blacklist_rule (
    id           BIGSERIAL   PRIMARY KEY,
    operator     TEXT        NOT NULL DEFAULT '',  -- trimmed; "(Ohne Betreiber / Fernverkehr)" = none
    line_pattern TEXT        NOT NULL DEFAULT '',  -- trimmed line name, or pattern with * and ?
    is_pattern   BOOLEAN     NOT NULL,
    like_pattern TEXT,                            -- lower-case LIKE form of a pattern
    comment      TEXT        NOT NULL DEFAULT '',
    position     INTEGER     NOT NULL,            -- order of the list (import, export)
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (operator, line_pattern),
    CHECK (operator <> '' OR line_pattern <> ''),
    CHECK (NOT is_pattern OR like_pattern IS NOT NULL)
);

-- ITCS/RBL source list as in rbl-auswertung (decision 2026-12-10): name, rms-RBL, Ausschließen.
-- A journey is hidden when an excluded source takes part in it (also "70;95").
CREATE TABLE IF NOT EXISTS itcs_source (
    source_id  TEXT        PRIMARY KEY CHECK (source_id <> '' AND strpos(source_id, ';') = 0),
    label      TEXT        NOT NULL DEFAULT '',
    rms_rbl    BOOLEAN     NOT NULL DEFAULT FALSE,
    excluded   BOOLEAN     NOT NULL DEFAULT FALSE,
    position   INTEGER     NOT NULL,             -- order of the list (import, export)
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
