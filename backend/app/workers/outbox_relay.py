"""Outbox relay — publishes committed outbox rows to Redis Streams.

Runs as its own process (`python -m app.workers.outbox_relay`). Claims
batches via the SECURITY DEFINER `outbox_claim_batch` (SKIP LOCKED safe
for multiple replicas), publishes each row's signed envelope to its
tenant stream, then marks `published_at` inside a tenant-scoped
transaction so RLS is respected.
"""

from __future__ import annotations

import asyncio
import json
import logging

from app.config import get_settings
from app.db.pool import close_pool, create_pool, tenant_conn
from app.db.redis_client import close_redis, create_redis, get_redis

log = logging.getLogger("outbox_relay")

POLL_INTERVAL_S = 1.0
BATCH_SIZE = 100
MAX_ATTEMPTS = 10

_DLQ_PUBLISHED_KEY = "outbox:dlq:published"
# Keep the marker after Postgres acknowledges: a worker with an expired
# lease can still retry. Redis runs the script without interleaving other
# commands, but does not roll back writes on errors, so undo a failed append.
_DLQ_PUBLISH = """
if redis.call('HSETNX', KEYS[2], ARGV[1], '1') == 0 then
    return 0
end
local result = redis.pcall('XADD', KEYS[1], '*', 'event', ARGV[2], 'error', ARGV[3])
if type(result) == 'table' and result.err then
    redis.call('HDEL', KEYS[2], ARGV[1])
    return result
end
return 1
"""


async def _claim_batch(limit: int):
    from app.db.pool import get_pool

    return await get_pool().fetch(
        "SELECT * FROM outbox_claim_batch($1)", limit
    )


async def _dead_letter_batch(limit: int):
    """Claim rows that exhausted all publish attempts — the regular
    claim filters attempts < MAX, so without this sweep they would
    strand unpublished forever."""
    from app.db.pool import get_pool

    return await get_pool().fetch(
        "SELECT * FROM outbox_dead_letter_batch($1)", limit
    )


async def _dead_letter_ack(row_ids: list[int]) -> None:
    """Mark DLQ publication complete for rows confirmed in Redis.
    Un-acked rows are re-leased by the sweep after claimed_at expires."""
    from app.db.pool import get_pool

    await get_pool().fetchval(
        "SELECT outbox_dead_letter_ack($1::bigint[])", row_ids
    )


async def _mark_published(tenant_id: str, row_id: int) -> None:
    async with tenant_conn(tenant_id) as conn:
        await conn.execute(
            "UPDATE outbox_events SET published_at = now(), "
            "claimed_at = NULL WHERE id = $1",
            row_id,
        )


async def _mark_failed(tenant_id: str, row_id: int, error: str) -> None:
    async with tenant_conn(tenant_id) as conn:
        await conn.execute(
            "UPDATE outbox_events SET last_error = $2, "
            "claimed_at = NULL WHERE id = $1",
            row_id, error[:1000],
        )


async def run_forever() -> None:
    settings = get_settings()
    await create_pool(settings)
    await create_redis(settings)
    r = get_redis()
    log.info("outbox relay started")
    try:
        while True:
            try:
                rows = await _claim_batch(BATCH_SIZE)
            except Exception:
                log.exception("outbox claim failed")
                await asyncio.sleep(POLL_INTERVAL_S)
                continue

            try:
                dead = await _dead_letter_batch(BATCH_SIZE)
            except Exception:
                log.exception("outbox dead-letter sweep failed")
                dead = []
            acked_ids: list[int] = []
            for row in dead:
                try:
                    await _dlq_fallback(
                        r, row, row["last_error"] or "max attempts exceeded"
                    )
                    acked_ids.append(row["id"])
                except Exception:
                    log.exception("dead-letter publish failed for %s", row["id"])
            if acked_ids:
                try:
                    await _dead_letter_ack(acked_ids)
                except Exception:
                    log.exception("dead-letter ack failed")

            for row in rows:
                payload = row["payload"]
                if isinstance(payload, str):
                    payload = json.loads(payload)
                stream = payload.get("stream")
                envelope = payload.get("envelope")
                try:
                    if not stream or envelope is None:
                        raise ValueError("outbox payload missing stream/envelope")
                    await r.xadd(stream, {"event": json.dumps(envelope)}, maxlen=100000)
                    await _mark_published(row["tenant_id"], row["id"])
                except Exception as exc:
                    log.warning("publish failed for outbox %s: %s", row["id"], exc)
                    # Exhausted rows are dead-lettered by the sweep above —
                    # calling _dlq_fallback here too would double-DLQ.
                    await _mark_failed(row["tenant_id"], row["id"], str(exc))
            if not rows:
                await asyncio.sleep(POLL_INTERVAL_S)
    finally:
        await close_redis()
        await close_pool()


async def _dlq_fallback(r, row, error: str) -> None:
    """Exhausted retries → dead-letter stream so nothing is silently lost."""
    payload = row["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    stream = payload.get("stream", "ingest:unknown")
    dlq = stream + ":dlq" if ":dlq" not in stream else stream
    publication_id = f"{row['tenant_id']}:{row['id']}"
    await r.eval(
        _DLQ_PUBLISH, 2, dlq, _DLQ_PUBLISHED_KEY,
        publication_id, json.dumps(payload), error[:1000],
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_forever())


if __name__ == "__main__":
    main()
