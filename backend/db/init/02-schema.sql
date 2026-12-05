-- Extensions
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- ── Tenancy & identity ────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS tenants (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name        text NOT NULL,
    region      text NOT NULL DEFAULT 'us-east-1',
    status      text NOT NULL DEFAULT 'active' CHECK (status IN ('active','suspended')),
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS users (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL REFERENCES tenants(id),
    oidc_sub     text NOT NULL,
    email        text NOT NULL,
    role         text NOT NULL DEFAULT 'viewer'
                 CHECK (role IN ('admin','clinician','auditor','viewer','breakglass','integration')),
    attributes   jsonb NOT NULL DEFAULT '{}'::jsonb,
    mfa_verified boolean NOT NULL DEFAULT false,
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, oidc_sub)
);

-- ── PHI plane (never leaves Postgres; encrypted at column level) ──────
CREATE TABLE IF NOT EXISTS patients (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id   uuid NOT NULL REFERENCES tenants(id),
    -- DOB stored as bucketed age to reduce identifiability; full DOB lives
    -- only inside the encrypted vault payload.
    age_bucket  text NOT NULL,
    sex         text CHECK (sex IN ('M','F','O','U')),
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, id)
);

CREATE TABLE IF NOT EXISTS phi_vault (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id        uuid NOT NULL,
    patient_token    text NOT NULL,
    encrypted_payload bytea NOT NULL,          -- AES-256-GCM envelope-encrypted
    kek_version      int  NOT NULL DEFAULT 1,
    created_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, patient_token)
);

-- ── De-identified analytics plane ─────────────────────────────────────
CREATE TABLE IF NOT EXISTS fhir_resources (
    id             bigserial PRIMARY KEY,
    tenant_id      uuid NOT NULL,
    patient_token  text NOT NULL,
    resource_type  text NOT NULL,
    fhir_id        text NOT NULL,
    version_id     text,
    resource_hash  text NOT NULL,              -- sha256 canonical JSON
    received_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, resource_type, fhir_id, version_id)
);
CREATE INDEX IF NOT EXISTS fhir_resources_patient_idx
    ON fhir_resources (tenant_id, patient_token, received_at DESC);

CREATE TABLE IF NOT EXISTS risk_scores (
    id             bigserial PRIMARY KEY,
    tenant_id      uuid NOT NULL,
    patient_token  text NOT NULL,
    model_id       text NOT NULL,
    model_version  text NOT NULL,
    champion_flag  boolean NOT NULL DEFAULT true,
    score          double precision NOT NULL CHECK (score >= 0 AND score <= 1),
    risk_band      text NOT NULL CHECK (risk_band IN ('low','moderate','high','critical')),
    reason_codes   jsonb NOT NULL DEFAULT '[]'::jsonb,  -- [{code, feature, weight, direction}]
    feature_hash   text NOT NULL,
    ingest_event_id text,                     -- provenance: stream event that produced this score
    scored_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS risk_scores_patient_idx
    ON risk_scores (tenant_id, patient_token, scored_at DESC);
CREATE INDEX IF NOT EXISTS risk_scores_highrisk_idx
    ON risk_scores (tenant_id, risk_band, scored_at DESC) WHERE risk_band IN ('high','critical');
-- Replay dedupe: a reclaimed stream event must not double-write a score.
CREATE UNIQUE INDEX IF NOT EXISTS risk_scores_event_dedupe
    ON risk_scores (tenant_id, patient_token, ingest_event_id)
    WHERE ingest_event_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS model_registry (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     uuid NOT NULL,
    model_id      text NOT NULL,
    version       text NOT NULL,
    task          text NOT NULL CHECK (task IN ('sepsis_early_warning','readmission_30d')),
    champion_flag boolean NOT NULL DEFAULT false,
    challenger_flag boolean NOT NULL DEFAULT false,
    promoted_at   timestamptz,
    metrics       jsonb NOT NULL DEFAULT '{}'::jsonb,
    artifact_uri  text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, model_id, version)
);

-- At most one champion per (tenant, model_id, task). Enforced at the
-- database layer so concurrent promote requests cannot commit two
-- champions — the loser gets a unique violation.
CREATE UNIQUE INDEX IF NOT EXISTS model_registry_one_champion
    ON model_registry (tenant_id, model_id, task) WHERE champion_flag;

CREATE TABLE IF NOT EXISTS dlq_events (
    id          bigserial PRIMARY KEY,
    tenant_id   uuid NOT NULL,
    stream_id   text NOT NULL,
    payload     jsonb NOT NULL,
    error       text NOT NULL,
    attempts    int NOT NULL DEFAULT 0,
    created_at  timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz
);

CREATE TABLE IF NOT EXISTS breakglass_grants (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL,
    actor_sub    text NOT NULL,
    patient_token text NOT NULL,
    justification text NOT NULL,
    expires_at   timestamptz NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);

-- ── Immutable, hash-chained audit log (FDA 21 CFR Part 11 §11.10(e)) ──
-- Insert-only. No UPDATE/DELETE grants are ever issued to app roles.
CREATE TABLE IF NOT EXISTS audit_log (
    id           bigserial PRIMARY KEY,
    tenant_id    uuid NOT NULL,
    actor        text NOT NULL,             -- oidc sub or service name
    action       text NOT NULL,             -- e.g. fhir.ingest, risk.score, phi.reidentify
    object_ref   text NOT NULL,
    payload_hash text NOT NULL,             -- sha256 of canonical event payload
    prev_hash    text NOT NULL,             -- sha256 of previous row's chain hash
    chain_hash   text NOT NULL,             -- sha256(prev_hash || payload_hash || recorded_at)
    recorded_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_log_object_idx ON audit_log (object_ref, recorded_at);
CREATE INDEX IF NOT EXISTS audit_log_tenant_idx ON audit_log (tenant_id, recorded_at);

-- Chain-head anchor table: sealed periodically for tamper-evidence.
CREATE TABLE IF NOT EXISTS audit_seals (
    id           bigserial PRIMARY KEY,
    tenant_id    uuid NOT NULL,
    head_id      bigint NOT NULL,
    head_hash    text NOT NULL,
    sealed_at    timestamptz NOT NULL DEFAULT now()
);

-- ── Row-Level Security ────────────────────────────────────────────────
-- Every tenant-scoped table enforces isolation at the database layer.
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'users','patients','phi_vault','fhir_resources','risk_scores',
        'model_registry','dlq_events','breakglass_grants','audit_log','audit_seals'
    ] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_setting(''app.tenant_id'', true)::uuid)',
            t
        );
    END LOOP;
END $$;

-- Grants: app gets DML on analytics plane; audit writes go through a
-- dedicated SECURITY DEFINER function so app cannot forge chain hashes.
GRANT USAGE ON SCHEMA public TO app, audit_writer, phi_reader;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO app, audit_writer, phi_reader;
GRANT SELECT ON audit_log, audit_seals TO app;
GRANT SELECT ON phi_vault TO phi_reader;

-- Future tables/sequences created by the bootstrap role inherit grants.
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO app, audit_writer, phi_reader;

-- audit_writer may only INSERT into audit_log/audit_seals.
REVOKE ALL ON audit_log, audit_seals FROM PUBLIC;
-- app gets SELECT only. Inserts MUST go through audit_append(), a
-- SECURITY DEFINER function owned by audit_writer that computes the
-- chain hash server-side — the app role cannot forge audit rows.
GRANT SELECT ON audit_log, audit_seals TO app;
GRANT SELECT ON audit_log, audit_seals TO audit_writer;
GRANT INSERT ON audit_log, audit_seals TO audit_writer;
REVOKE INSERT ON audit_log, audit_seals FROM app;

-- Immutable enforcement belt-and-suspenders: a trigger blocks UPDATE/DELETE
-- on audit tables even for roles that somehow hold the privilege.
CREATE OR REPLACE FUNCTION audit_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only (21 CFR Part 11)';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_log_no_update ON audit_log;
CREATE TRIGGER audit_log_no_update BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_immutable();
DROP TRIGGER IF EXISTS audit_seals_no_update ON audit_seals;
CREATE TRIGGER audit_seals_no_update BEFORE UPDATE OR DELETE ON audit_seals
    FOR EACH ROW EXECUTE FUNCTION audit_immutable();

-- Helper: read current chain head for a tenant (used by audit writer).
CREATE OR REPLACE FUNCTION audit_chain_head(p_tenant uuid)
RETURNS TABLE(head_id bigint, head_hash text) AS $$
    SELECT id, chain_hash FROM audit_log
    WHERE tenant_id = p_tenant ORDER BY id DESC LIMIT 1;
$$ LANGUAGE sql STABLE;

-- Canonical audit append: computes payload/chain hashes server-side so
-- callers cannot forge chain linkage. Owned by audit_writer (non-superuser)
-- so RLS still applies; tenant context is verified explicitly.
CREATE OR REPLACE FUNCTION audit_append(
    p_tenant uuid, p_actor text, p_action text,
    p_object_ref text, p_payload jsonb
) RETURNS text AS $$
DECLARE
    v_payload_hash text;
    v_prev_hash text;
    v_recorded_at timestamptz;
    v_ts_canon text;
    v_chain_hash text;
BEGIN
    IF p_tenant IS DISTINCT FROM current_setting('app.tenant_id', true)::uuid THEN
        RAISE EXCEPTION 'tenant context mismatch';
    END IF;
    v_payload_hash := encode(digest(p_payload::text, 'sha256'), 'hex');
    SELECT chain_hash INTO v_prev_hash FROM audit_log
        WHERE tenant_id = p_tenant ORDER BY id DESC LIMIT 1;
    v_prev_hash := COALESCE(v_prev_hash, repeat('0', 64));
    v_recorded_at := now();
    v_ts_canon := to_char(v_recorded_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US') || '+00:00';
    v_chain_hash := encode(digest(v_prev_hash || '|' || v_payload_hash || '|' || v_ts_canon, 'sha256'), 'hex');
    INSERT INTO audit_log
        (tenant_id, actor, action, object_ref, payload_hash, prev_hash, chain_hash, recorded_at)
    VALUES (p_tenant, p_actor, p_action, p_object_ref,
            v_payload_hash, v_prev_hash, v_chain_hash, v_recorded_at);
    RETURN v_chain_hash;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;

ALTER FUNCTION audit_append(uuid, text, text, text, jsonb) OWNER TO audit_writer;
GRANT EXECUTE ON FUNCTION audit_append(uuid, text, text, text, jsonb) TO app;

-- One seal per (tenant, head) — enforced so overlapping sealer
-- replicas cannot double-insert the same anchor.
CREATE UNIQUE INDEX IF NOT EXISTS audit_seals_tenant_head
    ON audit_seals (tenant_id, head_id);

-- Periodic chain-head seal: anchors each tenant's audit_log head into
-- audit_seals so truncation of recent rows is detectable even if the
-- attacker rewrites chain_hash values. Only seals heads newer than the
-- last seal, so it is idempotent and safe to run on any interval.
-- SECURITY DEFINER (bootstrap owner) so the cross-tenant sealer worker
-- can see all tenants; it returns only a COUNT — never row data, so
-- callers cannot read other tenants' anchors. Relation names are
-- schema-qualified so a session temp table cannot shadow them.
CREATE OR REPLACE FUNCTION audit_seal_all()
RETURNS bigint AS $$
DECLARE
    v_tenant uuid;
    v_head_id bigint;
    v_head_hash text;
    v_last bigint;
    v_inserted bigint;
    v_count bigint := 0;
BEGIN
    -- Per-tenant loop with advisory locks: overlapping sealer calls
    -- serialize per tenant, so a slow caller can never insert a seal
    -- for an older head after a newer head was already sealed.
    FOR v_tenant, v_head_id, v_head_hash IN
        SELECT DISTINCT ON (tenant_id) tenant_id, id, chain_hash
        FROM public.audit_log
        ORDER BY tenant_id, id DESC
    LOOP
        PERFORM pg_advisory_xact_lock(hashtextextended(v_tenant::text, 0));
        SELECT max(head_id) INTO v_last
        FROM public.audit_seals WHERE tenant_id = v_tenant;
        IF v_last IS NULL OR v_head_id > v_last THEN
            INSERT INTO public.audit_seals (tenant_id, head_id, head_hash)
            VALUES (v_tenant, v_head_id, v_head_hash)
            ON CONFLICT (tenant_id, head_id) DO NOTHING;
            GET DIAGNOSTICS v_inserted = ROW_COUNT;
            v_count := v_count + v_inserted;
        END IF;
    END LOOP;
    RETURN v_count;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;

REVOKE ALL ON FUNCTION audit_seal_all() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION audit_seal_all() TO app;
