-- Migration 003: dedupe risk_scores on event provenance so a reclaimed
-- Redis stream entry can't double-write a score (worker replay safety).
-- Run as the schema owner, e.g.:
--   psql "$OWNER_DATABASE_URL" -f backend/db/migrations/003_risk_scores_event_dedupe.sql
-- Idempotent: safe to run repeatedly.

\set ON_ERROR_STOP on
BEGIN;

-- Preflight: abort if duplicate (tenant, patient, event) rows already
-- exist — resolve them manually before creating the unique index.
DO $$
DECLARE dup_count int;
BEGIN
    SELECT count(*) INTO dup_count FROM (
        SELECT 1 FROM risk_scores
        WHERE ingest_event_id IS NOT NULL
        GROUP BY tenant_id, patient_token, ingest_event_id
        HAVING count(*) > 1
    ) d;
    IF dup_count > 0 THEN
        RAISE EXCEPTION 'risk_scores has % duplicate (tenant,patient,event) groups; dedupe manually first', dup_count;
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS risk_scores_event_dedupe
    ON risk_scores (tenant_id, patient_token, ingest_event_id)
    WHERE ingest_event_id IS NOT NULL;

COMMIT;
