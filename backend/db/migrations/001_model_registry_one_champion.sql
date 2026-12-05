-- Migration 001: single-champion invariant for model_registry.
--
-- db/init scripts only run on first database creation; existing
-- deployments must apply this manually before the promote/rollback
-- endpoints rely on the invariant. Run it as the database OWNER /
-- bootstrap superuser (POSTGRES_USER) — the runtime `app` role has
-- DML-only grants and cannot create indexes:
--
--   psql "$OWNER_DATABASE_URL" -f backend/db/migrations/001_model_registry_one_champion.sql
--
-- (the application's DATABASE_URL credentials stay unchanged)
--
-- The script is idempotent (IF NOT EXISTS) and refuses to create the
-- index while duplicate champions exist in any (tenant, model, task)
-- group — resolve those manually first (the DO block prints them).

DO $$
DECLARE
    dupes text;
BEGIN
    SELECT string_agg(format('%s/%s/%s (%s champions)',
                             tenant_id, model_id, task, n), '; ')
      INTO dupes
      FROM (
          SELECT tenant_id, model_id, task, count(*) AS n
            FROM model_registry
           WHERE champion_flag
           GROUP BY tenant_id, model_id, task
          HAVING count(*) > 1
      ) d;

    IF dupes IS NOT NULL THEN
        RAISE EXCEPTION
            'duplicate champions must be resolved before indexing: %', dupes;
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS model_registry_one_champion
    ON model_registry (tenant_id, model_id, task) WHERE champion_flag;
