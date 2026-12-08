"""Async scoring worker.

Consumes tenant-keyed Redis Streams in micro-batches (N or T window,
whichever first), scores via the configured adapter, persists risk_scores,
and routes failures to the per-tenant DLQ stream after max attempts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import socket
from typing import Any
from uuid import uuid4

from redis.exceptions import ResponseError

from app.config import get_settings
from app.db.pool import tenant_conn
from app.db.redis_client import get_redis
from app.sas.base import ScoreResult, feature_hash, risk_band
from app.sas.feature_contract import P1_FALLBACK, SEPSIS_FEATURES
from app.sas.factory import get_scoring_adapter
from app.security import envelope as envelope_mod
from app.services.ingest import dlq_name, stream_name
from app.security import audit as audit_mod
from app.workers.lifecycle import stop_signals, wait_or_stop, worker_resources

log = logging.getLogger("scoring_worker")

GROUP = "scoring-workers"
CONSUMER = f"{socket.gethostname()}-{uuid4().hex[:12]}"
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
_DEAD_LETTER = """
local pending = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[2], ARGV[2], 1)
if #pending == 0 or pending[1][3] < tonumber(ARGV[3])
    or pending[1][4] < tonumber(ARGV[4]) then
    return 0
end
local payload = ARGV[5]
if payload == '' then
    local entries = redis.call('XRANGE', KEYS[1], ARGV[2], ARGV[2])
    if #entries > 0 then
        local fields = entries[1][2]
        for i = 1, #fields, 2 do
            if fields[i] == 'event' then payload = fields[i + 1] end
        end
    end
end
redis.call('XADD', KEYS[2], '*', 'stream_id', ARGV[2], 'payload', payload, 'error', ARGV[6])
return redis.call('XACK', KEYS[1], ARGV[1], ARGV[2])
"""


async def _score_batch(adapter, batch: list[tuple[str, dict[str, Any]]], *, viya: bool):
    # CAS consumes the original SAS names; local adapters use lower case.
    results: dict[int, ScoreResult] = {}
    rows = []
    indices = []
    for i, (token, item) in enumerate(batch):
        features = item["features"]
        if len(features) != len(SEPSIS_FEATURES):
            results[i] = ScoreResult(
                model_id="sepsis-priors", model_version="0.1.0",
                score=P1_FALLBACK, risk_band=risk_band(P1_FALLBACK), champion_flag=False,
                reason_codes=[{"code": "fallback_missing_vitals"}],
            )
            continue
        indices.append(i)
        rows.append({
            "patient_token": token,
            "features": {key.upper(): value for key, value in features.items()} if viya else features,
        })
    if rows:
        scored = await adapter.score_batch(rows)
        if len(scored) != len(rows) or any(
            not math.isfinite(result.score) or not 0 <= result.score <= 1 for result in scored
        ):
            raise ValueError("scoring adapter returned an invalid batch")
        results.update(zip(indices, scored, strict=True))
    return [(token, results[i], event) for i, (token, event) in enumerate(batch)]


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


async def _dlq(r, stream, tenant_id, mid, payload, error, *, min_idle=0, min_deliveries=1):
    """Append and ack together; competing workers cannot write a second DLQ row."""
    await r.eval(
        _DEAD_LETTER, 2, stream, dlq_name(tenant_id),
        GROUP, mid, min_idle, min_deliveries, payload, error[:1000],
    )


async def _purge_poison_pending(r, stream: str, tenant_id: str, start: str = "-") -> str:
    """DLQ + ack pending entries delivered >= PENDING_MAX_DELIVERIES
    times — they crash or poison every scoring attempt."""
    try:
        pending = await r.xpending_range(
            stream, GROUP, min=start, max="+", count=100
        )
    except Exception:
        log.exception("xpending failed on %s", stream)
        return start
    next_start = "-"
    for entry in pending or []:
        # redis-py 5.x returns one dict per pending entry.
        try:
            mid = entry["message_id"]
            deliveries = entry["times_delivered"]
            idle = entry["time_since_delivered"]
        except (KeyError, TypeError):
            continue
        if len(pending) == 100:
            next_start = f"({mid}"
        if deliveries >= PENDING_MAX_DELIVERIES and idle >= PURGE_MIN_IDLE_MS:
            log.warning("poison pending message %s on %s", mid, stream)
            await _dlq(
                r, stream, tenant_id, mid, "", "max pending deliveries exceeded",
                min_idle=PURGE_MIN_IDLE_MS, min_deliveries=PENDING_MAX_DELIVERIES,
            )
    return next_start


async def _reclaim_pending(
    r, stream: str, start: str = "0-0",
) -> tuple[str, list[tuple[str, dict[str, Any]]]]:
    """XAUTOCLAIM pending entries idle > PENDING_IDLE_MS for this
    consumer. Returns (id, fields) pairs in the same shape xreadgroup
    yields, so callers can share the processing path."""
    try:
        result = await r.xautoclaim(
            stream, GROUP, CONSUMER,
            min_idle_time=PENDING_IDLE_MS,
            start_id=start,
            count=100,
        )
    except Exception:
        log.exception("xautoclaim failed on %s", stream)
        return start, []
    # Redis can return a nonzero cursor even if no entries were eligible
    # in the part of the pending list scanned by this call.
    cursor, entries = result[:2]
    return cursor, entries


async def _process_entries(
    r, stream: str, tenant_id: str, entries: list[tuple[str, dict[str, Any]]],
    adapter, settings, work_secret: str,
) -> None:
    """Parse, score, persist and ack a batch of stream entries — shared
    by the new-message path and the pending-reclaim path."""
    batch: list[tuple[str, dict[str, Any]]] = []
    score_ids: list[str] = []
    noop_ids: list[str] = []
    for mid, fields in entries:
        try:
            envelope = json.loads(fields.get("event", "{}"))
            if not isinstance(envelope, dict) or not envelope_mod.verify_envelope(work_secret, envelope):
                raise ValueError("invalid work-envelope signature")
            event = envelope["payload"]
            event_features = event.get("features") or {}
            event_id = event.get("event_id", mid)
            tokens = event.get("patient_tokens", [])
            if (
                not isinstance(event_features, dict) or not isinstance(tokens, list)
                or not all(isinstance(token, str) and token for token in tokens)
                or not isinstance(event_id, str) or not event_id
            ):
                raise ValueError("invalid work-envelope payload")
            rows = []
            for tok in tokens:
                feats = event_features.get(tok)
                if feats is None:
                    continue
                if not isinstance(feats, dict):
                    raise ValueError("invalid feature vector")
                canonical = {
                    key: value for key in SEPSIS_FEATURES
                    if type(value := feats.get(key)) in (int, float) and math.isfinite(value)
                }
                if canonical:
                    rows.append((tok, {"features": canonical, "event_id": event_id}))
        except (TypeError, ValueError, OverflowError) as exc:
            await _dlq(r, stream, tenant_id, mid, str(fields), str(exc))
            continue
        if rows:
            batch.extend(rows)
            score_ids.append(mid)
        else:
            noop_ids.append(mid)

    if noop_ids:
        await r.xack(stream, GROUP, *noop_ids)
    if not batch:
        return

    try:
        scored = await _score_batch(adapter, batch, viya=settings.scoring_adapter.lower() == "viya_rest")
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
        await r.xack(stream, GROUP, *score_ids)
    except Exception:
        # Keep retryable entries pending. Redis records delivery attempts;
        # the poison sweep handles exhaustion. A failed ack after commit is
        # also safe to retry because both scores and audit writes dedupe.
        log.exception("scoring batch failed; leaving %d entries pending", len(score_ids))


async def _require_dedupe_index() -> None:
    """Fail fast if migration 003 hasn't been applied — without the
    unique index the ON CONFLICT target doesn't exist."""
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


async def _read_batch(r, stream, settings, stop):
    async def read(count, block):
        result = await r.xreadgroup(GROUP, CONSUMER, {stream: ">"}, count=count, block=block)
        return [entry for _, entries in result for entry in entries]

    if stop.is_set():
        return []
    entries = await read(settings.scoring_batch_size, 1000)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.scoring_batch_window_ms / 1000
    while entries and len(entries) < settings.scoring_batch_size and not stop.is_set():
        remaining_ms = int((deadline - loop.time()) * 1000)
        if remaining_ms <= 0:
            break
        entries.extend(await read(settings.scoring_batch_size - len(entries), min(remaining_ms, 250)))
    return entries


async def run_forever(stop: asyncio.Event | None = None) -> None:
    settings = get_settings()
    stop = asyncio.Event() if stop is None else stop
    work_secret = settings.work_envelope_secret
    if settings.is_production and not work_secret:
        raise RuntimeError("WORK_ENVELOPE_SECRET required in production")
    if not work_secret:
        work_secret = "dev-envelope-secret"

    # Ensure consumer groups exist for every tenant stream lazily.
    log.info("scoring worker started (adapter=%s)", settings.scoring_adapter)

    async with worker_resources(settings) as stack:
        await _require_dedupe_index()
        adapter = get_scoring_adapter(settings)
        if close_adapter := getattr(adapter, "aclose", None):
            stack.push_async_callback(close_adapter)
        r = get_redis()
        positions: dict[str, tuple[str, str]] = {}
        while not stop.is_set():
            tenant_streams = {
                s async for s in r.scan_iter(match=stream_name("*")) if not s.endswith(":dlq")
            }
            positions = {s: pair for s, pair in positions.items() if s in tenant_streams}
            if not tenant_streams:
                await wait_or_stop(stop, 2)
                continue

            for stream in tenant_streams:
                if stop.is_set():
                    break
                tenant_id = stream.split(":", 1)[1]
                try:
                    await r.xgroup_create(stream, GROUP, id="0", mkstream=True)
                except ResponseError as exc:
                    if not str(exc).startswith("BUSYGROUP"):
                        raise

                # Reclaim entries left pending by a crashed/stalled
                # consumer — ">" never redelivers them on its own.
                try:
                    pending_start, claim_start = positions.get(stream, ("-", "0-0"))
                    pending_start = await _purge_poison_pending(r, stream, tenant_id, pending_start)
                    if stop.is_set():
                        break
                    claim_start, reclaimed = await _reclaim_pending(r, stream, claim_start)
                    positions[stream] = (pending_start, claim_start)
                    if reclaimed:
                        await _process_entries(
                            r, stream, tenant_id, reclaimed,
                            adapter, settings, work_secret,
                        )
                except Exception:
                    log.exception("pending reclaim failed on %s", stream)

                entries = await _read_batch(r, stream, settings, stop)
                if not entries:
                    continue

                await _process_entries(
                    r, stream, tenant_id, entries, adapter, settings,
                    work_secret,
                )
                await asyncio.sleep(0)


async def _run() -> None:
    stop = asyncio.Event()
    with stop_signals(stop):
        await run_forever(stop)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_run())


if __name__ == "__main__":
    main()
