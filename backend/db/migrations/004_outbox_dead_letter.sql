-- Migration 004: dead-letter sweep for exhausted outbox rows.
-- Rows that reach attempts >= 10 are excluded from outbox_claim_batch
-- forever; without this they strand unpublished and silent. Adds
-- dead_lettered_at plus the SECURITY DEFINER sweep function used by
-- the relay. Run as the schema owner:
--   psql "$OWNER_DATABASE_URL" -f backend/db/migrations/004_outbox_dead_letter.sql
-- Idempotent: safe to run repeatedly.

\set ON_ERROR_STOP on
BEGIN;

ALTER TABLE outbox_events
    ADD COLUMN IF NOT EXISTS dead_lettered_at timestamptz;

CREATE OR REPLACE FUNCTION outbox_dead_letter_batch(p_limit int)
RETURNS SETOF outbox_events AS $$
    UPDATE outbox_events
    SET dead_lettered_at = now()
    WHERE id IN (
        SELECT id FROM outbox_events
        WHERE published_at IS NULL
          AND dead_lettered_at IS NULL
          AND attempts >= 10
        ORDER BY id LIMIT p_limit
        FOR UPDATE SKIP LOCKED
    )
    RETURNING *;
$$ LANGUAGE sql SECURITY DEFINER SET search_path = public;

REVOKE ALL ON FUNCTION outbox_dead_letter_batch(int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION outbox_dead_letter_batch(int) TO app;

COMMIT;
