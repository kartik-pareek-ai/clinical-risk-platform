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
    dead_lettered_at timestamptz,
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

-- Idempotent publish claim: relay marks rows atomically.
-- SECURITY DEFINER (owner = bootstrap superuser) so the cross-tenant
-- relay can see all tenants' pending rows; the function only exposes
-- claim semantics, never arbitrary table access.
CREATE OR REPLACE FUNCTION outbox_claim_batch(p_limit int)
RETURNS SETOF outbox_events AS $$
    UPDATE outbox_events
    SET attempts = attempts + 1
    WHERE id IN (
        SELECT id FROM outbox_events
        WHERE published_at IS NULL AND attempts < 10
        ORDER BY id LIMIT p_limit
        FOR UPDATE SKIP LOCKED
    )
    RETURNING *;
$$ LANGUAGE sql SECURITY DEFINER SET search_path = public;

-- Exhausted-retry sweep: rows at MAX attempts are never claimed again,
-- so the relay dead-letters them exactly once via this function.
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
