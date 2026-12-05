"""Unit tests for scoring_worker pending-message reclaim (B4)."""

import pytest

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

    async def xadd(self, name, fields):
        self.dlq_writes.append((name, fields))


@pytest.fixture
def patched_dlq(monkeypatch):
    """Route _dlq's get_redis() to a shared fake so xadd is observable."""
    fake = FakeRedis()

    def fake_get_redis():
        return fake

    monkeypatch.setattr(sw, "get_redis", fake_get_redis)
    return fake


@pytest.mark.asyncio
async def test_reclaim_returns_claimed_entries():
    r = FakeRedis(claim_result=("0-0", [
        ("1-1", {"event": "{}"}),
        ("2-1", {"event": "{}"}),
    ]))
    out = await sw._reclaim_pending(r, "score:t1")
    assert out == [("1-1", {"event": "{}"}), ("2-1", {"event": "{}"})]


@pytest.mark.asyncio
async def test_reclaim_empty_on_error():
    class Boom:
        async def xautoclaim(self, *a, **k):
            raise RuntimeError("redis down")

    assert await sw._reclaim_pending(Boom(), "s") == []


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
