-- Migration 004: dead-letter sweep for exhausted outbox rows.
-- Rows that reach attempts >= 10 are excluded from outbox_claim_batch
-- forever; without this they strand unpublished and silent.
--
-- Design: claimed_at is a publish lease. The claim function stamps it;
-- _mark_published/_mark_failed clear it. The sweep only leases rows
-- whose lease is absent or stale (>10 min), so it can never grab a row
-- whose final publish attempt is in flight on another replica.
-- dead_lettered_at is set only by outbox_dead_letter_ack AFTER the
-- relay confirms a new or prior DLQ append in Redis. A failed or
-- interrupted publication stays retryable when the lease expires.
--
-- Run as the schema owner:
--   psql "$OWNER_DATABASE_URL" -f backend/db/migrations/004_outbox_dead_letter.sql
-- Idempotent: safe to run repeatedly.

\set ON_ERROR_STOP on
BEGIN;

ALTER TABLE outbox_events
    ADD COLUMN IF NOT EXISTS claimed_at timestamptz,
    ADD COLUMN IF NOT EXISTS dead_lettered_at timestamptz;

CREATE OR REPLACE FUNCTION outbox_claim_batch(p_limit int)
RETURNS SETOF outbox_events AS $$
    UPDATE outbox_events
    SET attempts = attempts + 1, claimed_at = now()
    WHERE id IN (
        SELECT id FROM outbox_events
        WHERE published_at IS NULL AND attempts < 10
        ORDER BY id LIMIT p_limit
        FOR UPDATE SKIP LOCKED
    )
    RETURNING *;
$$ LANGUAGE sql SECURITY DEFINER SET search_path = public;
REVOKE ALL ON FUNCTION outbox_claim_batch(int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION outbox_claim_batch(int) TO app;

CREATE OR REPLACE FUNCTION outbox_dead_letter_batch(p_limit int)
RETURNS SETOF outbox_events AS $$
    UPDATE outbox_events
    SET claimed_at = now()
    WHERE id IN (
        SELECT id FROM outbox_events
        WHERE published_at IS NULL
          AND dead_lettered_at IS NULL
          AND attempts >= 10
          AND (claimed_at IS NULL
               OR claimed_at < now() - interval '10 minutes')
        ORDER BY id LIMIT p_limit
        FOR UPDATE SKIP LOCKED
    )
    RETURNING *;
$$ LANGUAGE sql SECURITY DEFINER SET search_path = public;
REVOKE ALL ON FUNCTION outbox_dead_letter_batch(int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION outbox_dead_letter_batch(int) TO app;

CREATE OR REPLACE FUNCTION outbox_dead_letter_ack(p_ids bigint[])
RETURNS int AS $$
    WITH updated AS (
        UPDATE outbox_events
        SET dead_lettered_at = now(), claimed_at = NULL
        WHERE id = ANY(p_ids) AND dead_lettered_at IS NULL
        RETURNING id
    )
    SELECT count(*)::int FROM updated;
$$ LANGUAGE sql SECURITY DEFINER SET search_path = public;
REVOKE ALL ON FUNCTION outbox_dead_letter_ack(bigint[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION outbox_dead_letter_ack(bigint[]) TO app;

COMMIT;
