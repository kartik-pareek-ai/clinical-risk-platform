"""Async scoring worker.

Consumes tenant-keyed Redis Streams in micro-batches (N or T window,
whichever first), scores via the configured adapter, persists risk_scores,
and routes failures to the per-tenant DLQ stream after max attempts.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from app.config import get_settings
from app.db.pool import create_pool, close_pool, tenant_conn
from app.db.redis_client import create_redis, close_redis, get_redis
from app.sas.base import feature_hash
from app.sas.factory import get_scoring_adapter
from app.security import envelope as envelope_mod
from app.services.ingest import dlq_name, stream_name
from app.security import audit as audit_mod

log = logging.getLogger("scoring_worker")

MAX_ATTEMPTS = 3
GROUP = "scoring-workers"
CONSUMER = "worker-1"
# Pending entries idle longer than this are reclaimed via XAUTOCLAIM —
# covers the crash window where xreadgroup ">" never redelivers.
# MUST stay above PURGE_MIN_IDLE_MS: the purge runs before reclaim each
# loop, so a stale poison entry hits the DLQ before it can be
# re-claimed and have its idle timer reset forever.
PENDING_IDLE_MS = 90_000
# Entries delivered this many times without success are poison.
PENDING_MAX_DELIVERIES = 5
# A poison entry is only purged after also sitting idle this long —
# proves no replica claimed it for an active scoring attempt
# (deliveries alone can't distinguish in-flight from failed loops,
# and XPENDING only reports time since last delivery).
PURGE_MIN_IDLE_MS = 60_000


async def _score_batch(settings, adapter, batch: list[tuple[str, dict[str, Any]]]):
    rows = [{"patient_token": t, "features": ev.get("features", {})} for t, ev in batch]
    results = await adapter.score_batch(rows)
    return [
        (t, res, ev) for (t, ev), res in zip(batch, results)
    ]


async def _persist_scores(conn, tenant_id: str, scored) -> int:
    """Insert score rows, deduping on (patient, ingest_event) so a
    reclaimed/replayed event can't double-write. Returns rows inserted."""
    inserted = 0
    for token, res, ev in scored:
        features = ev.get("features", {})
        row = await conn.fetchrow(
            """
            INSERT INTO risk_scores
                (tenant_id, patient_token, model_id, model_version, champion_flag,
                 score, risk_band, reason_codes, feature_hash, ingest_event_id)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
            ON CONFLICT (tenant_id, patient_token, ingest_event_id)
                WHERE ingest_event_id IS NOT NULL
            DO NOTHING
            RETURNING id
            """,
            tenant_id, token, res.model_id, res.model_version, res.champion_flag,
            res.score, res.risk_band, json.dumps(res.reason_codes),
            feature_hash(features), ev.get("event_id"),
        )
        if row is not None:
            inserted += 1
    return inserted


async def _dlq(tenant_id: str, stream_id: str, payload: str, error: str) -> None:
    r = get_redis()
    await r.xadd(dlq_name(tenant_id), {
        "stream_id": stream_id, "payload": payload, "error": error[:1000],
    })


async def _purge_poison_pending(r, stream: str, tenant_id: str) -> None:
    """DLQ + ack pending entries delivered >= PENDING_MAX_DELIVERIES
    times — they crash or poison every scoring attempt."""
    try:
        pending = await r.xpending_range(
            stream, GROUP, min="-", max="+", count=100
        )
    except Exception:
        return
    for entry in pending or []:
        # redis-py 5.x returns one dict per pending entry.
        try:
            mid = entry["message_id"]
            deliveries = entry["times_delivered"]
            idle = entry["time_since_delivered"]
        except (KeyError, TypeError):
            continue
        if deliveries >= PENDING_MAX_DELIVERIES and idle >= PURGE_MIN_IDLE_MS:
            log.warning("poison pending message %s on %s", mid, stream)
            await _dlq(tenant_id, mid, "", "max pending deliveries exceeded")
            await r.xack(stream, GROUP, mid)


async def _reclaim_pending(r, stream: str) -> list[tuple[str, dict[str, Any]]]:
    """XAUTOCLAIM pending entries idle > PENDING_IDLE_MS for this
    consumer. Returns (id, fields) pairs in the same shape xreadgroup
    yields, so callers can share the processing path."""
    try:
        result = await r.xautoclaim(
            stream, GROUP, CONSUMER,
            min_idle_time=PENDING_IDLE_MS,
            start_id="0-0",
            count=100,
        )
    except Exception:
        log.exception("xautoclaim failed on %s", stream)
        return []
    # redis-py: (next_start_id, [(id, fields), ...], deleted_ids?)
    msgs = result[1] if isinstance(result, (list, tuple)) else []
    return [(mid, fields) for mid, fields in (msgs or [])]


async def _process_entries(
    r, stream: str, tenant_id: str, entries: list[tuple[str, dict[str, Any]]],
    adapter, settings, work_secret: str,
) -> None:
    """Parse, score, persist and ack a batch of stream entries — shared
    by the new-message path and the pending-reclaim path."""
    batch: list[tuple[str, dict[str, Any]]] = []
    ids: list[str] = []
    for mid, fields in entries:
        ids.append(mid)
        try:
            envelope = json.loads(fields.get("event", "{}"))
            if not envelope_mod.verify_envelope(work_secret, envelope):
                raise ValueError("invalid work-envelope signature")
            event = envelope["payload"]
            event_features = event.get("features") or {}
            event_id = event.get("event_id", mid)
            for tok in event.get("patient_tokens", []):
                feats = event_features.get(tok, {})
                if feats:
                    batch.append(
                        (tok, {"features": feats, "event_id": event_id})
                    )
        except (json.JSONDecodeError, KeyError, ValueError) as exc:
            await _dlq(tenant_id, mid, str(fields), str(exc))
            await r.xack(stream, GROUP, mid)

    if not batch:
        return

    try:
        scored = await _score_batch(settings, adapter, batch)
        async with tenant_conn(tenant_id) as conn:
            inserted = await _persist_scores(conn, tenant_id, scored)
            if inserted:
                await audit_mod.append_audit(
                    conn,
                    audit_mod.AuditEvent(
                        tenant_id=tenant_id, actor="scoring-worker",
                        action="risk.score", object_ref=stream,
                        payload={"batch_size": inserted,
                                 "adapter": settings.scoring_adapter},
                    ),
                )
        await r.xack(stream, GROUP, *ids)
    except Exception as exc:  # breaker → DLQ
        log.exception("scoring batch failed")
        for mid in ids:
            await _dlq(tenant_id, mid, "", str(exc))
            await r.xack(stream, GROUP, mid)


async def _require_dedupe_index() -> None:
    """Fail fast if migration 003 hasn't been applied — without the
    unique index the ON CONFLICT target doesn't exist, every batch
    errors, and entries get DLQ'd/acked as if scored."""
    from app.db.pool import get_pool

    exists = await get_pool().fetchval(
        "SELECT 1 FROM pg_indexes "
        "WHERE schemaname = 'public' "
        "AND indexname = 'risk_scores_event_dedupe'"
    )
    if not exists:
        raise RuntimeError(
            "risk_scores_event_dedupe index missing — apply "
            "db/migrations/003_risk_scores_event_dedupe.sql before "
            "starting the scoring worker"
        )


async def run_forever() -> None:
    settings = get_settings()
    await create_pool(settings)
    await create_redis(settings)
    await _require_dedupe_index()
    adapter = get_scoring_adapter(settings)
    r = get_redis()
    work_secret = settings.work_envelope_secret
    if settings.is_production and not work_secret:
        raise RuntimeError("WORK_ENVELOPE_SECRET required in production")
    if not work_secret:
        work_secret = "dev-envelope-secret"

    # Ensure consumer groups exist for every tenant stream lazily.
    log.info("scoring worker started (adapter=%s)", settings.scoring_adapter)

    try:
        while True:
            streams = await r.keys(f"{stream_name('*')}")
            tenant_streams = [s for s in streams if not s.endswith(":dlq")]
            if not tenant_streams:
                await asyncio.sleep(2)
                continue

            for stream in tenant_streams:
                tenant_id = stream.split(":", 1)[1]
                try:
                    await r.xgroup_create(stream, GROUP, id="0", mkstream=True)
                except Exception:
                    pass  # group exists

                # Reclaim entries left pending by a crashed/stalled
                # consumer — ">" never redelivers them on its own.
                try:
                    await _purge_poison_pending(r, stream, tenant_id)
                    reclaimed = await _reclaim_pending(r, stream)
                    if reclaimed:
                        await _process_entries(
                            r, stream, tenant_id, reclaimed,
                            adapter, settings, work_secret,
                        )
                except Exception:
                    log.exception("pending reclaim failed on %s", stream)

                msgs = await r.xreadgroup(
                    GROUP, CONSUMER, {stream: ">"},
                    count=settings.scoring_batch_size,
                    block=2000,
                )
                if not msgs:
                    continue

                entries = [e for _s, es in msgs for e in es]
                await _process_entries(
                    r, stream, tenant_id, entries, adapter, settings,
                    work_secret,
                )
                await asyncio.sleep(0)
    finally:
        await close_redis()
        await close_pool()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_forever())


if __name__ == "__main__":
    main()
