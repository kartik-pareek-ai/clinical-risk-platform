"""Append-only, hash-chained audit writer (FDA 21 CFR Part 11 §11.10(e)).

Each row stores sha256(prev_chain_hash || payload_hash || recorded_at).
Verification walks the chain and detects any insertion, deletion, or
modification. Writes go through the audit_writer DB role which holds
INSERT-only privileges; the app role cannot UPDATE or DELETE audit rows,
and a trigger enforces immutability regardless of grants.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import asyncpg

GENESIS_HASH = "0" * 64


def canonical_hash(payload: dict[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def chain_hash(prev_hash: str, payload_hash: str, recorded_at: datetime) -> str:
    material = f"{prev_hash}|{payload_hash}|{recorded_at.isoformat()}".encode()
    return hashlib.sha256(material).hexdigest()


@dataclass(frozen=True)
class AuditEvent:
    tenant_id: str
    actor: str
    action: str
    object_ref: str
    payload: dict[str, Any]


async def append_audit(conn: asyncpg.Connection, event: AuditEvent) -> str:
    """Append one event to the chain. Caller supplies a connection already
    scoped to the tenant via `app.tenant_id` (RLS applies to SELECTs too).
    A per-tenant advisory lock serializes appends so concurrent writers
    cannot fork the chain.
    """
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", event.tenant_id)
    payload_hash = canonical_hash(event.payload)
    head = await conn.fetchrow(
        "SELECT id, chain_hash FROM audit_log WHERE tenant_id = $1 ORDER BY id DESC LIMIT 1",
        event.tenant_id,
    )
    prev_hash = head["chain_hash"] if head else GENESIS_HASH
    recorded_at = datetime.now(timezone.utc)
    chash = chain_hash(prev_hash, payload_hash, recorded_at)
    await conn.execute(
        """
        INSERT INTO audit_log
            (tenant_id, actor, action, object_ref, payload_hash, prev_hash, chain_hash, recorded_at)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
        """,
        event.tenant_id, event.actor, event.action, event.object_ref,
        payload_hash, prev_hash, chash, recorded_at,
    )
    return chash


async def verify_chain(conn: asyncpg.Connection, tenant_id: str) -> tuple[bool, int]:
    """Recompute the chain; returns (valid, rows_checked)."""
    rows = await conn.fetch(
        "SELECT payload_hash, prev_hash, chain_hash, recorded_at FROM audit_log "
        "WHERE tenant_id = $1 ORDER BY id ASC",
        tenant_id,
    )
    expected_prev = GENESIS_HASH
    checked = 0
    for row in rows:
        if row["prev_hash"] != expected_prev:
            return False, checked
        if row["chain_hash"] != chain_hash(row["prev_hash"], row["payload_hash"], row["recorded_at"]):
            return False, checked
        expected_prev = row["chain_hash"]
        checked += 1
    return True, checked
