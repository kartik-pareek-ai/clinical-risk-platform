"""Audit trail query endpoints — auditor/admin roles only."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from app.auth.oidc import Principal, require_role
from app.db.pool import tenant_conn
from app.security.audit import verify_chain

router = APIRouter()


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
            WHERE tenant_id = $1 AND object_ref = $2
            ORDER BY id ASC LIMIT $3
            """,
            principal.tenant_id, object_ref, limit,
        )
    return {"events": [dict(r) for r in rows], "count": len(rows)}


@router.get("/audit/verify")
async def audit_verify(
    principal: Principal = Depends(require_role("auditor", "admin")),
) -> dict[str, Any]:
    """Recompute the tenant's audit hash chain (tamper-evidence check)."""
    async with tenant_conn(principal.tenant_id) as conn:
        valid, checked = await verify_chain(conn, principal.tenant_id)
    return {"chain_valid": valid, "rows_checked": checked}
