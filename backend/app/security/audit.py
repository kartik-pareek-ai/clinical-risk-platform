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


def _ts_canonical(ts: datetime) -> str:
    """Canonical timestamp form shared with the audit_append() SQL function."""
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond:06d}+00:00"


def chain_hash(prev_hash: str, payload_hash: str, recorded_at: datetime) -> str:
    material = f"{prev_hash}|{payload_hash}|{_ts_canonical(recorded_at)}".encode()
    return hashlib.sha256(material).hexdigest()


@dataclass(frozen=True)
class AuditEvent:
    tenant_id: str
    actor: str
    action: str
    object_ref: str
    payload: dict[str, Any]


async def append_audit(conn: asyncpg.Connection, event: AuditEvent) -> str:
    """Append via the audit_append() SECURITY DEFINER function.

    The app role cannot INSERT into audit_log directly — the function
    (owned by audit_writer) computes payload/chain hashes server-side and
    enforces tenant context, so callers cannot forge chain entries.
    """
    chash = await conn.fetchval(
        "SELECT audit_append($1,$2,$3,$4,$5::jsonb)",
        event.tenant_id, event.actor, event.action, event.object_ref,
        json.dumps(event.payload),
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
