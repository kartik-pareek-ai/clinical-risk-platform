-- Migration 002: audit_seal_all() for databases created before the
-- sealing function existed. Run as the database OWNER / bootstrap
-- superuser (POSTGRES_USER) — SECURITY DEFINER functions must be
-- created by an owner that can bypass RLS:
--
--   psql "$OWNER_DATABASE_URL" -f backend/db/migrations/002_audit_seal_function.sql
--
-- (the application's DATABASE_URL credentials stay unchanged)
-- Idempotent: CREATE OR REPLACE + GRANT are safe to rerun.

CREATE OR REPLACE FUNCTION audit_seal_all()
RETURNS SETOF audit_seals AS $$
BEGIN
    RETURN QUERY
    WITH heads AS (
        SELECT DISTINCT ON (tenant_id) tenant_id, id, chain_hash
        FROM audit_log
        ORDER BY tenant_id, id DESC
    ), last_seals AS (
        SELECT DISTINCT ON (tenant_id) tenant_id, head_id
        FROM audit_seals
        ORDER BY tenant_id, id DESC
    ), ins AS (
        INSERT INTO audit_seals (tenant_id, head_id, head_hash)
        SELECT h.tenant_id, h.id, h.chain_hash
        FROM heads h
        LEFT JOIN last_seals s ON s.tenant_id = h.tenant_id
        WHERE s.head_id IS NULL OR h.id > s.head_id
        RETURNING *
    )
    SELECT * FROM ins;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;

GRANT EXECUTE ON FUNCTION audit_seal_all() TO app;
