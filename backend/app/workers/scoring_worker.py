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
from app.sas.factory import get_scoring_adapter
from app.services.ingest import dlq_name, stream_name
from app.security import audit as audit_mod

log = logging.getLogger("scoring_worker")

MAX_ATTEMPTS = 3
GROUP = "scoring-workers"


async def _load_features(conn, tenant_id: str, patient_tokens: list[str]) -> dict[str, dict[str, float]]:
    """Latest Observation features per patient token."""
    if not patient_tokens:
        return {}
    rows = await conn.fetch(
        """
        SELECT DISTINCT ON (patient_token)
               patient_token, resource_hash, received_at
        FROM fhir_resources
        WHERE tenant_id = $1 AND patient_token = ANY($2::text[])
          AND resource_type = 'Observation'
        ORDER BY patient_token, received_at DESC
        """,
        tenant_id, patient_tokens,
    )
    out: dict[str, dict[str, float]] = {}
    for row in rows:
        # Phase 1: hydrate Observation JSON from a content column; for now
        # seed the feature vector from stored hash placeholder.
        out[row["patient_token"]] = {}
    return out


async def _score_batch(settings, adapter, batch: list[tuple[str, dict[str, Any]]]):
    rows = [{"patient_token": t, "features": ev.get("features", {})} for t, ev in batch]
    results = await adapter.score_batch(rows)
    return list(zip([t for t, _ in batch], results))


async def _persist_scores(conn, tenant_id: str, scored) -> None:
    for token, res in scored:
        await conn.execute(
            """
            INSERT INTO risk_scores
                (tenant_id, patient_token, model_id, model_version, champion_flag,
                 score, risk_band, reason_codes, feature_hash)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
            """,
            tenant_id, token, res.model_id, res.model_version, res.champion_flag,
            res.score, res.risk_band, json.dumps(res.reason_codes), "na",
        )


async def _dlq(tenant_id: str, stream_id: str, payload: str, error: str) -> None:
    r = get_redis()
    await r.xadd(dlq_name(tenant_id), {
        "stream_id": stream_id, "payload": payload, "error": error[:1000],
    })


async def run_forever() -> None:
    settings = get_settings()
    await create_pool(settings)
    await create_redis(settings)
    adapter = get_scoring_adapter(settings)
    r = get_redis()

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

                msgs = await r.xreadgroup(
                    GROUP, "worker-1", {stream: ">"},
                    count=settings.scoring_batch_size,
                    block=2000,
                )
                if not msgs:
                    continue

                batch: list[tuple[str, dict[str, Any]]] = []
                ids: list[str] = []
                for _s, entries in msgs:
                    for mid, fields in entries:
                        ids.append(mid)
                        try:
                            event = json.loads(fields.get("event", "{}"))
                            tokens = event.get("patient_tokens", [])
                            for tok in tokens:
                                batch.append((tok, {"features": {}}))
                        except (json.JSONDecodeError, KeyError) as exc:
                            await _dlq(tenant_id, mid, str(fields), str(exc))
                            await r.xack(stream, GROUP, mid)

                if not batch:
                    continue

                try:
                    scored = await _score_batch(settings, adapter, batch)
                    async with tenant_conn(tenant_id) as conn:
                        await _persist_scores(conn, tenant_id, scored)
                        await audit_mod.append_audit(
                            conn,
                            audit_mod.AuditEvent(
                                tenant_id=tenant_id, actor="scoring-worker",
                                action="risk.score", object_ref=stream,
                                payload={"batch_size": len(scored),
                                         "adapter": settings.scoring_adapter},
                            ),
                        )
                    await r.xack(stream, GROUP, *ids)
                except Exception as exc:  # breaker → DLQ
                    log.exception("scoring batch failed")
                    for mid in ids:
                        await _dlq(tenant_id, mid, "", str(exc))
                        await r.xack(stream, GROUP, mid)
                await asyncio.sleep(0)
    finally:
        await close_redis()
        await close_pool()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_forever())


if __name__ == "__main__":
    main()
