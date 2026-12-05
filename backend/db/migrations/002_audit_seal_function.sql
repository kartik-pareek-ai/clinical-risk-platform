-- Migration 002: audit_seal_all() + seal uniqueness for databases
-- created before the sealing function existed. Run as the database
-- OWNER / bootstrap superuser (POSTGRES_USER) — SECURITY DEFINER
-- functions must be created by an owner that can bypass RLS:
--
--   psql "$OWNER_DATABASE_URL" -f backend/db/migrations/002_audit_seal_function.sql
--
-- (the application's DATABASE_URL credentials stay unchanged)
-- Idempotent: DROP IF EXISTS + CREATE + IF NOT EXISTS index are safe
-- to rerun. NOTE: audit_seals is append-only (no UPDATE/DELETE), so if
-- duplicate (tenant_id, head_id) seals somehow already exist the unique
-- index below fails — resolve manually; the preflight reports them.

-- Preflight: refuse to index while duplicate seals exist.
DO $$
DECLARE
    dupes text;
BEGIN
    SELECT string_agg(format('%s/head %s (%s rows)',
                             tenant_id, head_id, n), '; ')
      INTO dupes
      FROM (
          SELECT tenant_id, head_id, count(*) AS n
            FROM audit_seals
           GROUP BY tenant_id, head_id
          HAVING count(*) > 1
      ) d;
    IF dupes IS NOT NULL THEN
        RAISE EXCEPTION
            'duplicate audit_seals rows must be resolved before indexing: %',
            dupes;
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS audit_seals_tenant_head
    ON audit_seals (tenant_id, head_id);

-- Return type changed from SETOF audit_seals to bigint (count-only),
-- so the function must be dropped before recreation.
DROP FUNCTION IF EXISTS audit_seal_all();

CREATE FUNCTION audit_seal_all()
RETURNS bigint AS $$
DECLARE
    v_count bigint;
BEGIN
    WITH heads AS (
        SELECT DISTINCT ON (tenant_id) tenant_id, id, chain_hash
        FROM public.audit_log
        ORDER BY tenant_id, id DESC
    ), last_seals AS (
        SELECT DISTINCT ON (tenant_id) tenant_id, head_id
        FROM public.audit_seals
        ORDER BY tenant_id, id DESC
    ), ins AS (
        INSERT INTO public.audit_seals (tenant_id, head_id, head_hash)
        SELECT h.tenant_id, h.id, h.chain_hash
        FROM heads h
        LEFT JOIN last_seals s ON s.tenant_id = h.tenant_id
        WHERE s.head_id IS NULL OR h.id > s.head_id
        ON CONFLICT (tenant_id, head_id) DO NOTHING
        RETURNING 1
    )
    SELECT count(*) INTO v_count FROM ins;
    RETURN v_count;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;

REVOKE ALL ON FUNCTION audit_seal_all() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION audit_seal_all() TO app;
