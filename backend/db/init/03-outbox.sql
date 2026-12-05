-- Phase 1: transactional outbox + work-queue durability.
-- Ingest commits clinical state AND an outbox row in one transaction;
-- the relay publishes to Redis Streams afterwards. No committed state
-- can ever lack a corresponding queue event.

CREATE TABLE IF NOT EXISTS outbox_events (
    id            bigserial PRIMARY KEY,
    tenant_id     uuid NOT NULL,
    event_type    text NOT NULL,
    payload       jsonb NOT NULL,
    published_at  timestamptz,
    attempts      int NOT NULL DEFAULT 0,
    claimed_at    timestamptz,   -- publish lease; cleared on success/failure
    dead_lettered_at timestamptz, -- set only AFTER the DLQ write succeeds
    last_error    text,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS outbox_unpublished_idx
    ON outbox_events (id) WHERE published_at IS NULL;

ALTER TABLE outbox_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE outbox_events FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON outbox_events
    USING (tenant_id = current_setting('app.tenant_id', true)::uuid);

GRANT SELECT, INSERT, UPDATE ON outbox_events TO app;
GRANT USAGE, SELECT ON SEQUENCE outbox_events_id_seq TO app;

-- Idempotent publish claim: relay marks rows atomically and takes a
-- claimed_at lease so the dead-letter sweep can't grab a row whose
-- final publish attempt is still in flight.
-- SECURITY DEFINER (owner = bootstrap superuser) so the cross-tenant
-- relay can see all tenants' pending rows; the function only exposes
-- claim semantics, never arbitrary table access.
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

-- Exhausted-retry sweep: claims (leases) rows at MAX attempts whose
-- publish lease is absent or stale (>10 min — covers relay crashes).
-- Sets claimed_at only; dead_lettered_at is set by the ack function
-- after the DLQ write succeeds, so a failed XADD stays retryable.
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

-- Acknowledge dead-letter publication: only call after the DLQ XADD
-- succeeded. Un-acked rows become sweep-eligible again after the
-- claimed_at lease expires (at-least-once DLQ semantics).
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
