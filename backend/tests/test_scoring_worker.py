"""Unit tests for scoring_worker pending-message reclaim (B4)."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from app.config import Settings
from app.sas.base import ScoreResult
from app.security.envelope import sign_envelope
from app.workers import scoring_worker as sw


class FakeRedis:
    def __init__(self, pending=None, claim_result=None):
        self._pending = pending or []
        self._claim_result = claim_result or ("0-0", [])
        self.acked = []
        self.dlq_writes = []

    async def xpending_range(self, stream, group, min, max, count):
        return self._pending

    async def xautoclaim(self, stream, group, consumer, min_idle_time,
                         start_id="0-0", count=None):
        return self._claim_result

    async def xack(self, stream, group, *ids):
        self.acked.append(ids)

    async def eval(self, script, count, stream, name, group, mid, idle, deliveries, payload, error):
        self.dlq_writes.append((name, {"stream_id": mid, "payload": payload, "error": error}))
        await self.xack(stream, group, mid)


@pytest.fixture
def patched_dlq():
    return FakeRedis()


@pytest.mark.asyncio
async def test_reclaim_returns_claimed_entries():
    r = FakeRedis(claim_result=("3-0", [
        ("1-1", {"event": "{}"}),
        ("2-1", {"event": "{}"}),
    ]))
    cursor, out = await sw._reclaim_pending(r, "score:t1")
    assert cursor == "3-0"
    assert out == [("1-1", {"event": "{}"}), ("2-1", {"event": "{}"})]


@pytest.mark.asyncio
async def test_reclaim_empty_on_error():
    class Boom:
        async def xautoclaim(self, *a, **k):
            raise RuntimeError("redis down")

    assert await sw._reclaim_pending(Boom(), "s", "1-0") == ("1-0", [])


@pytest.mark.asyncio
async def test_purge_dlqs_high_delivery_entries(patched_dlq):
    patched_dlq._pending = [
        {"message_id": "1-1", "consumer": "worker-1",
         "time_since_delivered": 700_000,
         "times_delivered": sw.PENDING_MAX_DELIVERIES},   # poison
        {"message_id": "2-1", "consumer": "worker-1",
         "time_since_delivered": 90_000, "times_delivered": 2},  # retryable
        {"message_id": "3-1", "consumer": "worker-1",
         "time_since_delivered": 700_000, "times_delivered": 9},   # stale + high deliveries
        {"message_id": "4-1", "consumer": "worker-1",
         "time_since_delivered": 5_000, "times_delivered": 9},     # actively scored — keep
        {"message_id": "5-1", "consumer": "worker-1",
         "time_since_delivered": 50_000, "times_delivered": 5},     # < purge idle — keep
        {"message_id": "6-1", "consumer": "worker-1",
         "time_since_delivered": 70_000, "times_delivered": 5},     # stale poison — purge
    ]
    await sw._purge_poison_pending(patched_dlq, "score:t1", "t1")
    # deliveries >= MAX and idle >= PURGE_MIN_IDLE_MS → dlq+ack
    assert patched_dlq.dlq_writes, "expected DLQ writes"
    assert patched_dlq.acked, "expected acks"
    purged = [mid for ids in patched_dlq.acked for mid in ids]
    assert "1-1" in purged and "3-1" in purged and "6-1" in purged
    assert "2-1" not in purged   # deliveries below max
    assert "4-1" not in purged   # idle below purge minimum (in-flight)
    assert "5-1" not in purged   # idle 50s < 60s purge window


@pytest.mark.asyncio
async def test_purge_skips_low_delivery(patched_dlq):
    patched_dlq._pending = [("9-9", "worker-1", 90_000, 1)]
    await sw._purge_poison_pending(patched_dlq, "s", "t1")
    assert patched_dlq.dlq_writes == []
    assert patched_dlq.acked == []


@pytest.mark.asyncio
async def test_transient_failure_retries_only_scoreable_messages(monkeypatch):
    r = FakeRedis()
    adapter = AsyncMock()
    score = ScoreResult("test", "1", 0.3, "low")
    adapter.score_batch.side_effect = [RuntimeError("temporary outage"), [score]]
    persist = AsyncMock(return_value=1)
    audit = AsyncMock()

    @asynccontextmanager
    async def tenant_conn(_):
        yield object()

    monkeypatch.setattr(sw, "tenant_conn", tenant_conn)
    monkeypatch.setattr(sw, "_persist_scores", persist)
    monkeypatch.setattr(sw.audit_mod, "append_audit", audit)

    def message(mid, features):
        event = {"event_id": mid, "patient_tokens": ["pt"], "features": {"pt": features}}
        return mid, {"event": json.dumps(sign_envelope("key", event))}

    scoreable = message("3-0", {
        "heart_rate": 80, "spo2": 96, "temperature": 37, "wbc": 10, "systolic_bp": 120,
    })
    await sw._process_entries(
        r, "ingest:t", "t",
        [("1-0", {"event": "[]"}), message("2-0", {}), scoreable],
        adapter, Settings(), "key",
    )
    assert r.acked == [("1-0",), ("2-0",)]
    assert len(r.dlq_writes) == 1
    persist.assert_not_awaited()
    await sw._process_entries(r, "ingest:t", "t", [scoreable], adapter, Settings(), "key")
    assert r.acked[-1] == ("3-0",)
    assert len(r.dlq_writes) == 1
    assert set(adapter.score_batch.call_args.args[0][0]["features"]) == set(sw.SEPSIS_FEATURES)
    audit.assert_awaited_once()


@pytest.mark.asyncio
async def test_shutdown_returns_batch_already_read_without_next_read():
    r = AsyncMock()
    stop = asyncio.Event()

    async def read(*_, **__):
        stop.set()
        return [("s", [("1-0", {"event": "{}"})])]

    r.xreadgroup.side_effect = read
    assert await sw._read_batch(r, "s", Settings(), stop) == [("1-0", {"event": "{}"})]
    assert await sw._read_batch(r, "s", Settings(), stop) == []
    r.xreadgroup.assert_awaited_once()
