"""Risk read APIs — latest scores + reason codes for a patient token."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.auth.oidc import Principal, require_role
from app.db.pool import tenant_conn

router = APIRouter()

_SCORE_COLS = """
    patient_token, model_id, model_version, champion_flag,
    score, risk_band, reason_codes, scored_at
"""


def _decode_reason_codes(record: dict[str, Any]) -> dict[str, Any]:
    rc = record.get("reason_codes")
    if isinstance(rc, str):
        try:
            record["reason_codes"] = json.loads(rc)
        except json.JSONDecodeError:
            record["reason_codes"] = []
    return record


@router.get("/risk/{patient_token}")
async def latest_risk(
    patient_token: str,
    principal: Principal = Depends(require_role("clinician", "admin", "auditor")),
) -> dict[str, Any]:
    async with tenant_conn(principal.tenant_id) as conn:
        row = await conn.fetchrow(
            f"""
            SELECT {_SCORE_COLS}
            FROM risk_scores
            WHERE tenant_id = $1 AND patient_token = $2
            ORDER BY scored_at DESC LIMIT 1
            """,
            principal.tenant_id, patient_token,
        )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No scores for patient")
    return _decode_reason_codes(dict(row))


@router.get("/risk")
async def list_high_risk(
    band: str | None = Query(default=None, pattern="^(low|moderate|high|critical)$"),
    limit: int = Query(default=50, ge=1, le=500),
    principal: Principal = Depends(require_role("clinician", "admin", "auditor")),
) -> dict[str, Any]:
    # Select each patient's latest score first, then apply band filter —
    # filtering before DISTINCT ON would return stale rows.
    async with tenant_conn(principal.tenant_id) as conn:
        rows = await conn.fetch(
            f"""
            SELECT {_SCORE_COLS} FROM (
                SELECT DISTINCT ON (patient_token) {_SCORE_COLS}
                FROM risk_scores
                WHERE tenant_id = $1
                ORDER BY patient_token, scored_at DESC
            ) latest
            WHERE ($2::text IS NULL OR risk_band = $2)
            ORDER BY scored_at DESC
            LIMIT $3
            """,
            principal.tenant_id, band, limit,
        )
    return {
        "patients": [_decode_reason_codes(dict(r)) for r in rows],
        "count": len(rows),
    }
