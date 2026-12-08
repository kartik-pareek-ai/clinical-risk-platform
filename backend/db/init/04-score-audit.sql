CREATE TABLE IF NOT EXISTS public.score_audit_entries (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id uuid NOT NULL,
    recorded_at timestamptz NOT NULL,
    alert boolean NOT NULL,
    record_hash text NOT NULL,
    entry jsonb NOT NULL,
    UNIQUE (tenant_id, record_hash)
);

CREATE INDEX IF NOT EXISTS score_audit_latest
    ON public.score_audit_entries (tenant_id, recorded_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS score_audit_latest_alert
    ON public.score_audit_entries (tenant_id, recorded_at DESC, id DESC) WHERE alert;

ALTER TABLE public.score_audit_entries ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.score_audit_entries FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON public.score_audit_entries;
CREATE POLICY tenant_isolation ON public.score_audit_entries
    USING (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);

REVOKE ALL ON public.score_audit_entries FROM PUBLIC, app;
GRANT SELECT, INSERT ON public.score_audit_entries TO app;
