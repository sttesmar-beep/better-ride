-- Data migrations, applied by init_schema() after schema.sql.
-- Every statement must be idempotent: init-db runs on every update.

-- 2026-12-09: HAPI moves from hrt1/hrt2 to its own context (docs/entscheidungen.md).
-- On a bucket/metric that already exists under the new key, the new key wins.
UPDATE kpi_snapshot AS o
SET context = 'hapi', system_id = 'rmv-open-data'
WHERE o.source = 'hapi' AND o.context = 'hrt1' AND o.system_id = 'hrt2'
  AND NOT EXISTS (
      SELECT 1 FROM kpi_snapshot AS n
      WHERE n.source = 'hapi' AND n.context = 'hapi' AND n.system_id = 'rmv-open-data'
        AND n.bucket = o.bucket AND n.metric = o.metric
  );
DELETE FROM kpi_snapshot WHERE source = 'hapi' AND context = 'hrt1' AND system_id = 'hrt2';
UPDATE fetch_run
SET context = 'hapi', system_id = 'rmv-open-data'
WHERE source = 'hapi' AND context = 'hrt1' AND system_id = 'hrt2';

-- 2026-12-09: the simple operator blacklist becomes rules ("operator only").
-- Entries are moved (deleted from the old table), so a rule deleted later never comes back.
WITH moved AS (
    DELETE FROM operator_blacklist RETURNING operator, comment, created_at
)
INSERT INTO blacklist_rule (operator, line_pattern, is_pattern, like_pattern, comment, position, created_at)
SELECT operator, '', FALSE, NULL, comment,
       (SELECT COALESCE(max(position), 0) FROM blacklist_rule) + row_number() OVER (ORDER BY operator),
       created_at
FROM moved
WHERE btrim(operator) <> ''
ON CONFLICT (operator, line_pattern) DO NOTHING;

-- 2026-12-10: fields for the weekly file (fdepdate, larrdate, op_long). Older days stay empty.
ALTER TABLE trip_day ADD COLUMN IF NOT EXISTS first_departure_date TEXT;
ALTER TABLE trip_day ADD COLUMN IF NOT EXISTS last_arrival_date TEXT;
ALTER TABLE trip_day ADD COLUMN IF NOT EXISTS op_long TEXT;
