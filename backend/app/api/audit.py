"""Audit trail query endpoints — auditor/admin roles only."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Query

from app.auth.oidc import Principal, require_role
from app.config import Settings, get_settings
from app.db.pool import tenant_conn
from app.security.audit import verify_chain
from app.services.score_audit import ScoreAuditor

router = APIRouter()


@router.get("/audit/verify")
async def audit_verify(
    principal: Principal = Depends(require_role("auditor", "admin")),
) -> dict[str, Any]:
    """Recompute the tenant's audit hash chain (tamper-evidence check)."""
    async with tenant_conn(principal.tenant_id) as conn:
        valid, checked = await verify_chain(conn, principal.tenant_id)
    return {"chain_valid": valid, "rows_checked": checked}


@router.get("/audit/scores")
async def audit_scores(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    alert_only: bool = Query(default=False),
    principal: Principal = Depends(require_role("clinician", "admin")),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Paginated scoring-audit feed for the clinical dashboard.

    Reads the JSONL scoring audit (newest first), scoped to the caller's
    tenant. Bounded tail-read keeps memory flat as the log grows.
    """
    auditor = ScoreAuditor(settings.score_audit_log_path)
    entries = await asyncio.to_thread(auditor.read_tail)
    tenant_entries = [
        e for e in entries if e.get("tenant_id") == principal.tenant_id
    ]
    if alert_only:
        tenant_entries = [e for e in tenant_entries if e.get("tier_a_alert")]
    tenant_entries.sort(key=lambda e: str(e.get("ts", "")), reverse=True)
    total = len(tenant_entries)
    page = tenant_entries[offset : offset + limit]
    return {
        "entries": page,
        "count": len(page),
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/audit/{object_ref:path}")
async def audit_trail(
    object_ref: str,
    limit: int = Query(default=100, ge=1, le=1000),
    principal: Principal = Depends(require_role("auditor", "admin")),
) -> dict[str, Any]:
    async with tenant_conn(principal.tenant_id) as conn:
        rows = await conn.fetch(
            """
            SELECT id, actor, action, object_ref, payload_hash,
                   prev_hash, chain_hash, recorded_at
            FROM audit_log
            WHERE tenant_id = $1
              AND (object_ref = $2 OR starts_with(object_ref, $2 || ':'))
            ORDER BY id ASC LIMIT $3
            """,
            principal.tenant_id, object_ref, limit,
        )
    return {"events": [dict(r) for r in rows], "count": len(rows)}
