-- Migration 002: audit_seal_all() + seal uniqueness for databases
-- created before the sealing function existed. Run as the database
-- OWNER / bootstrap superuser (POSTGRES_USER) — SECURITY DEFINER
-- functions must be created by an owner that can bypass RLS:
--
--   psql "$OWNER_DATABASE_URL" -f backend/db/migrations/002_audit_seal_function.sql
--
-- (the application's DATABASE_URL credentials stay unchanged)
--
-- Fail-closed: ON_ERROR_STOP aborts on the first error and the whole
-- file runs in one transaction, so a failed preflight or index leaves
-- the database untouched. Idempotent on success: DROP IF EXISTS +
-- CREATE + IF NOT EXISTS index are safe to rerun. NOTE: audit_seals is
-- append-only (no UPDATE/DELETE), so if duplicate (tenant_id, head_id)
-- seals somehow already exist the unique index below fails — resolve
-- manually; the preflight reports them.

\set ON_ERROR_STOP on

BEGIN;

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
    v_tenant uuid;
    v_head_id bigint;
    v_head_hash text;
    v_last bigint;
    v_inserted bigint;
    v_count bigint := 0;
BEGIN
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

COMMIT;
