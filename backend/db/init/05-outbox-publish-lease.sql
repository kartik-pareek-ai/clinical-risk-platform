CREATE OR REPLACE FUNCTION public.outbox_claim_batch(p_limit int)
RETURNS SETOF public.outbox_events AS $$
    UPDATE public.outbox_events
    SET attempts = attempts + 1, claimed_at = now()
    WHERE id IN (
        SELECT id FROM public.outbox_events
        WHERE published_at IS NULL
          AND dead_lettered_at IS NULL
          AND attempts < 10
          AND (claimed_at IS NULL OR claimed_at < now() - interval '10 minutes')
        ORDER BY id LIMIT greatest(0, least(coalesce(p_limit, 0), 100))
        FOR UPDATE SKIP LOCKED
    )
    RETURNING *;
$$ LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp;
REVOKE ALL ON FUNCTION public.outbox_claim_batch(int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.outbox_claim_batch(int) TO app;
