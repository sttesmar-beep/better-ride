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
