"""Live-database integration tests — RLS isolation, audit immutability,
outbox claiming. Run only when TEST_DATABASE_URL is set (CI service or
local docker compose)."""

from __future__ import annotations

import json
import os
import uuid

import asyncpg
import pytest
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.workers.outbox_relay import _DLQ_PUBLISHED_KEY, _dlq_fallback
from app.workers import scoring_worker as sw
from app.config import Settings
from app.db.pool import close_pool, create_pool
from app.services.score_audit import PostgresScoreAuditor

DSN = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://app:change-me-dev-only@localhost:5432/clinical_risk",
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("RUN_INTEGRATION_TESTS"),
        reason="set RUN_INTEGRATION_TESTS=1 with a live Postgres",
    ),
]


@pytest.fixture
async def conn():
    c = await asyncpg.connect(DSN)
    yield c
    await c.close()


@pytest.fixture
async def tenants(conn):
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    await conn.execute(
        "INSERT INTO tenants (id, name) VALUES ($1,$2),($3,$4) ON CONFLICT DO NOTHING",
        a, "tenant-a", b, "tenant-b",
    )
    return a, b


@pytest.mark.asyncio
async def test_score_audit_pages_are_tenant_scoped_ordered_and_append_only(conn, tenants):
    a, b = tenants
    await create_pool(Settings(database_url=DSN))
    try:
        audit = PostgresScoreAuditor()
        a1 = {"ts": "2026-01-01T10:00:00+00:00", "tenant_id": a, "request_id": "a1", "tier_a_alert": True}
        a2 = {**a1, "request_id": "a2", "tier_a_alert": False}
        await audit.insert(a1)
        await audit.insert(a2)
        await audit.insert(a1)
        await audit.insert({**a1, "tenant_id": b, "request_id": "b1"})
        assert await audit.page(a, 1, 0, False) == ([a2], 2)
        assert await audit.page(a, 1, 1, False) == ([a1], 2)
        assert await audit.page(a, 1, 2, False) == ([], 2)
        assert await audit.page(a, 10, 0, True) == ([a1], 1)
        assert await audit.recent(a, 2) == [a1, a2]
        await conn.execute("SELECT set_config('app.tenant_id', $1, false)", a)
        assert await conn.fetchval("SELECT count(*) FROM score_audit_entries") == 2
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("DELETE FROM score_audit_entries")
    finally:
        await close_pool()


@pytest.mark.asyncio
async def test_worker_dead_letter_is_idempotent_and_preserves_exhausted_entry():
    redis = Redis.from_url(os.getenv(
        "TEST_REDIS_URL", "redis://:dev-redis-secret-change-me@localhost:6379/0"
    ), decode_responses=True)
    tenant = str(uuid.uuid4())
    stream = f"ingest:{tenant}"
    dead = f"{stream}:dlq"
    try:
        await redis.xgroup_create(stream, sw.GROUP, mkstream=True)
        mid = await redis.xadd(stream, {"event": "original"})
        await redis.xreadgroup(sw.GROUP, "test", {stream: ">"})
        await sw._dlq(redis, stream, tenant, mid, "", "exhausted", min_deliveries=2)
        assert await redis.xlen(dead) == 0
        await redis.xclaim(stream, sw.GROUP, "second", 0, [mid])
        for _ in range(2):
            await sw._dlq(redis, stream, tenant, mid, "", "exhausted", min_deliveries=2)
        assert [fields for _, fields in await redis.xrange(dead)] == [
            {"stream_id": mid, "payload": "original", "error": "exhausted"}
        ]
        assert (await redis.xpending(stream, sw.GROUP))["pending"] == 0
    finally:
        await redis.delete(stream, dead)
        await redis.aclose()


@pytest.mark.asyncio
async def test_rls_blocks_cross_tenant_read(conn, tenants):
    ta, tb = tenants
    await conn.execute("SELECT set_config('app.tenant_id', $1, false)", ta)
    await conn.execute(
        "INSERT INTO fhir_resources (tenant_id, patient_token, resource_type, fhir_id, version_id, resource_hash) "
        "VALUES ($1,'pt-x','Observation','o1','','h')",
        ta,
    )
    # Same connection, switch tenant — must see zero rows.
    await conn.execute("SELECT set_config('app.tenant_id', $1, false)", tb)
    count = await conn.fetchval(
        "SELECT count(*) FROM fhir_resources WHERE patient_token = 'pt-x'"
    )
    assert count == 0


@pytest.mark.asyncio
async def test_rls_blocks_cross_tenant_write(conn, tenants):
    ta, tb = tenants
    await conn.execute("SELECT set_config('app.tenant_id', $1, false)", tb)
    with pytest.raises(asyncpg.PostgresError):
        await conn.execute(
            "INSERT INTO fhir_resources (tenant_id, patient_token, resource_type, fhir_id, version_id, resource_hash) "
            "VALUES ($1,'pt-y','Observation','o2','','h')",
            ta,  # writing as tenant A while scoped to tenant B
        )


@pytest.mark.asyncio
async def test_audit_append_and_verify(conn, tenants):
    ta, _ = tenants
    await conn.execute("SELECT set_config('app.tenant_id', $1, false)", ta)
    ch1 = await conn.fetchval(
        "SELECT audit_append($1,'tester','test.action','obj-1','{}'::jsonb)", ta
    )
    ch2 = await conn.fetchval(
        "SELECT audit_append($1,'tester','test.action','obj-2','{}'::jsonb)", ta
    )
    assert ch1 != ch2
    rows = await conn.fetch(
        "SELECT chain_hash, prev_hash FROM audit_log WHERE tenant_id=$1 ORDER BY id", ta
    )
    assert rows[1]["prev_hash"] == rows[0]["chain_hash"]


@pytest.mark.asyncio
async def test_audit_immutability(conn, tenants):
    ta, _ = tenants
    await conn.execute("SELECT set_config('app.tenant_id', $1, false)", ta)
    await conn.fetchval(
        "SELECT audit_append($1,'tester','test.action','obj-3','{}'::jsonb)", ta
    )
    with pytest.raises(asyncpg.PostgresError, match="append-only"):
        await conn.execute("UPDATE audit_log SET actor='mallory' WHERE tenant_id=$1", ta)
    with pytest.raises(asyncpg.PostgresError):
        await conn.execute("DELETE FROM audit_log WHERE tenant_id=$1", ta)
    # Direct INSERT bypassing audit_append must be denied for app role.
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await conn.execute(
            "INSERT INTO audit_log (tenant_id, actor, action, object_ref, payload_hash, prev_hash, chain_hash) "
            "VALUES ($1,'x','y','z','h','h','h')", ta
        )


@pytest.mark.asyncio
async def test_audit_tenant_mismatch_rejected(conn, tenants):
    ta, tb = tenants
    await conn.execute("SELECT set_config('app.tenant_id', $1, false)", ta)
    with pytest.raises(asyncpg.PostgresError, match="tenant context mismatch"):
        await conn.fetchval(
            "SELECT audit_append($1,'tester','test.action','obj','{}'::jsonb)", tb
        )


@pytest.mark.asyncio
async def test_audit_seal_anchors_chain_head(conn, tenants):
    """audit_seal_all() seals each tenant's latest audit head; reruns
    only seal newer heads (idempotent). The function returns a count
    only — seal rows are verified through the tenant's own RLS view."""
    ta, tb = tenants
    await conn.execute("SELECT set_config('app.tenant_id', $1, false)", ta)
    await conn.fetchval(
        "SELECT audit_append($1,'tester','test.action','obj-s','{}'::jsonb)", ta
    )
    head = await conn.fetchrow(
        "SELECT id, chain_hash FROM audit_log WHERE tenant_id=$1 "
        "ORDER BY id DESC LIMIT 1", ta
    )
    # audit_seal_all is SECURITY DEFINER (bootstrap owner) — callable
    # from the app-scoped connection, returns only a count.
    n = await conn.fetchval("SELECT audit_seal_all()")
    assert n >= 1
    seal = await conn.fetchrow(
        "SELECT head_id, head_hash FROM audit_seals WHERE tenant_id=$1",
        ta,
    )
    assert seal["head_id"] == head["id"]
    assert seal["head_hash"] == head["chain_hash"]
    # Second run with no new audit rows seals nothing.
    await conn.fetchval("SELECT audit_seal_all()")
    count2 = await conn.fetchval(
        "SELECT count(*) FROM audit_seals WHERE tenant_id=$1", ta
    )
    assert count2 == 1

    # A new audit row produces a new seal on the next run.
    await conn.fetchval(
        "SELECT audit_append($1,'tester','test.action','obj-s2','{}'::jsonb)", ta
    )
    head2 = await conn.fetchrow(
        "SELECT id FROM audit_log WHERE tenant_id=$1 ORDER BY id DESC LIMIT 1",
        ta,
    )
    await conn.fetchval("SELECT audit_seal_all()")
    latest = await conn.fetchrow(
        "SELECT head_id FROM audit_seals WHERE tenant_id=$1 "
        "ORDER BY id DESC LIMIT 1", ta
    )
    assert latest["head_id"] == head2["id"]
    assert latest["head_id"] > head["id"]


@pytest.mark.asyncio
async def test_outbox_claim_and_publish(conn, tenants):
    ta, _ = tenants
    await conn.execute("SELECT set_config('app.tenant_id', $1, false)", ta)
    await conn.execute(
        "INSERT INTO outbox_events (tenant_id, event_type, payload) VALUES ($1,'scoring.request','{}'::jsonb)",
        ta,
    )
    # claim_batch is SECURITY DEFINER — callable without tenant GUC.
    claimed = await conn.fetch("SELECT * FROM outbox_claim_batch(10)")
    ours = [r for r in claimed if str(r["tenant_id"]) == ta]
    assert len(ours) == 1
    assert ours[0]["attempts"] == 1
    other_claim = await conn.fetch("SELECT * FROM outbox_claim_batch(100)")
    assert all(row["id"] != ours[0]["id"] for row in other_claim)
    await conn.execute("SELECT set_config('app.tenant_id', $1, false)", ta)
    await conn.execute(
        "UPDATE outbox_events SET published_at = now() WHERE id = $1", ours[0]["id"]
    )
    remaining = await conn.fetchval(
        "SELECT count(*) FROM outbox_events WHERE id = $1 AND published_at IS NULL",
        ours[0]["id"],
    )
    assert remaining == 0


@pytest.mark.asyncio
async def test_outbox_dead_letter_retries_without_duplicate_append(conn, tenants):
    tenant, _ = tenants
    stream = f"ingest:{tenant}"
    dlq = f"{stream}:dlq"
    payload = {"stream": stream, "envelope": {"synthetic": True}}
    await conn.execute("SELECT set_config('app.tenant_id', $1, false)", tenant)
    row_id = await conn.fetchval(
        "INSERT INTO outbox_events (tenant_id, event_type, payload, attempts) "
        "VALUES ($1, 'scoring.request', $2::jsonb, 10) RETURNING id",
        tenant, json.dumps(payload),
    )

    async def claim():
        rows = await conn.fetch("SELECT * FROM outbox_dead_letter_batch(10)")
        return next((row for row in rows if row["id"] == row_id), None)

    async def expire_lease():
        await conn.execute(
            "UPDATE outbox_events SET claimed_at = now() - interval '11 minutes' WHERE id = $1",
            row_id,
        )

    redis_url = os.getenv("TEST_REDIS_URL", "redis://:dev-redis-secret-change-me@localhost:6379/0")
    async with Redis.from_url(redis_url, decode_responses=True) as redis:
        try:
            row = await claim()
            assert row is not None
            assert row["dead_lettered_at"] is None
            assert row["claimed_at"] is not None
            assert await claim() is None

            # XADD must fail without leaving a marker for this row.
            await redis.set(dlq, "wrong type")
            with pytest.raises(ResponseError, match="WRONGTYPE"):
                await _dlq_fallback(redis, row, "max attempts exceeded")
            await redis.delete(dlq)

            await expire_lease()
            row = await claim()
            assert row is not None
            assert row["dead_lettered_at"] is None
            # Redis executes the write, but the relay stops before acknowledging.
            await _dlq_fallback(redis, row, "max attempts exceeded")

            await expire_lease()
            row = await claim()
            assert row is not None
            assert row["dead_lettered_at"] is None
            await _dlq_fallback(redis, row, "max attempts exceeded")
            entries = await redis.xrange(dlq)
            assert len(entries) == 1
            assert json.loads(entries[0][1]["event"]) == payload
            assert entries[0][1]["error"] == "max attempts exceeded"

            assert await conn.fetchval("SELECT outbox_dead_letter_ack($1)", [row_id]) == 1
            state = await conn.fetchrow(
                "SELECT dead_lettered_at, claimed_at FROM outbox_events WHERE id = $1", row_id
            )
            assert state["dead_lettered_at"] is not None
            assert state["claimed_at"] is None
            assert await claim() is None
        finally:
            await redis.delete(dlq)
            await redis.hdel(_DLQ_PUBLISHED_KEY, f"{tenant}:{row_id}")
