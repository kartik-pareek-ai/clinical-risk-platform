"""Break-glass access workflow — time-boxed PHI re-identification.

Gap-analysis S5/X4: `breakglass_grants` and the `phi_vault` decryption
path existed but had no API surface. This module implements the
documented flow:

  1. A principal holding the `breakglass` role (or admin) requests a
     grant: patient_token + mandatory justification + bounded TTL.
     The grant is audit-logged (`breakglass.grant_created`).
  2. Within the grant window, the same actor calls /reidentify; the
     endpoint validates an unexpired grant for (tenant, actor,
     patient_token), decrypts the phi_vault envelope via the configured
     KMS provider, and returns the Patient resource. Every call is
     audit-logged (`phi.reidentify`) with the grant id.

Grants are single-patient and single-actor; there is no consumed flag,
so repeat calls inside the TTL are permitted but each is audited.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.auth.oidc import Principal, require_role
from app.config import Settings, get_settings
from app.db.pool import tenant_conn
from app.security import kms as kms_mod
from app.security.audit import AuditEvent, append_audit
from app.security.tokenizer import is_valid_token

router = APIRouter()

_MAX_GRANT_TTL_MINUTES = 8 * 60  # 8 hours — emergency access, not a shift


class GrantRequest(BaseModel):
    patient_token: str = Field(min_length=8, max_length=128)
    justification: str = Field(min_length=10, max_length=2000)
    ttl_minutes: int = Field(default=60, ge=1, le=_MAX_GRANT_TTL_MINUTES)


class ReidentifyRequest(BaseModel):
    patient_token: str = Field(min_length=8, max_length=128)


async def _audit(
    conn: Any, tenant_id: str, actor: str, action: str, obj: str,
    payload: dict[str, Any],
) -> None:
    await append_audit(
        conn,
        AuditEvent(
            tenant_id=tenant_id, actor=actor, action=action,
            object_ref=obj, payload=payload,
        ),
    )


@router.post("/breakglass/grants", status_code=status.HTTP_201_CREATED)
async def create_grant(
    body: GrantRequest,
    principal: Principal = Depends(require_role("breakglass", "admin")),
) -> dict[str, Any]:
    if not is_valid_token(body.patient_token):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "Invalid patient_token format")
    expires = datetime.now(timezone.utc) + timedelta(minutes=body.ttl_minutes)
    async with tenant_conn(principal.tenant_id) as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO breakglass_grants
                (tenant_id, actor_sub, patient_token, justification, expires_at)
            VALUES ($1,$2,$3,$4,$5)
            RETURNING id, patient_token, justification, expires_at, created_at
            """,
            principal.tenant_id, principal.sub, body.patient_token,
            body.justification, expires,
        )
        grant_id = str(row["id"])
        await _audit(
            conn, principal.tenant_id, principal.sub,
            "breakglass.grant_created", f"breakglass:{grant_id}",
            {"patient_token": body.patient_token,
             "justification": body.justification,
             "ttl_minutes": body.ttl_minutes,
             "expires_at": expires.isoformat()},
        )
    return {
        "id": grant_id,
        "patient_token": row["patient_token"],
        "justification": row["justification"],
        "expires_at": row["expires_at"].isoformat()
        if hasattr(row["expires_at"], "isoformat") else row["expires_at"],
        "created_at": row["created_at"].isoformat()
        if hasattr(row["created_at"], "isoformat") else row["created_at"],
    }


@router.get("/breakglass/grants")
async def list_grants(
    patient_token: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=50, ge=1, le=200),
    principal: Principal = Depends(require_role("admin", "auditor")),
) -> dict[str, Any]:
    async with tenant_conn(principal.tenant_id) as conn:
        rows = await conn.fetch(
            """
            SELECT id, actor_sub, patient_token, justification,
                   expires_at, created_at
            FROM breakglass_grants
            WHERE tenant_id = $1
              AND ($2::text IS NULL OR patient_token = $2)
            ORDER BY created_at DESC
            LIMIT $3
            """,
            principal.tenant_id, patient_token, limit,
        )
    return {"grants": [dict(r) for r in rows], "count": len(rows)}


@router.post("/breakglass/reidentify")
async def reidentify(
    body: ReidentifyRequest,
    principal: Principal = Depends(require_role("breakglass", "admin")),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Decrypt the phi_vault Patient resource for a granted token.

    Requires an unexpired grant owned by THIS actor for THIS patient —
    grants are not transferable between users or patients."""
    async with tenant_conn(principal.tenant_id) as conn:
        grant = await conn.fetchrow(
            """
            SELECT id, expires_at FROM breakglass_grants
            WHERE tenant_id = $1 AND actor_sub = $2
              AND patient_token = $3 AND expires_at > now()
            ORDER BY created_at DESC LIMIT 1
            """,
            principal.tenant_id, principal.sub, body.patient_token,
        )
        if grant is None:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "No active break-glass grant for this actor and patient",
            )
        vault = await conn.fetchrow(
            """
            SELECT encrypted_payload, kek_version FROM phi_vault
            WHERE tenant_id = $1 AND patient_token = $2
            """,
            principal.tenant_id, body.patient_token,
        )
        if vault is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "No PHI vault entry for patient_token",
            )
        await _audit(
            conn, principal.tenant_id, principal.sub, "phi.reidentify",
            # object_ref is stored plaintext (payload is hash-only), so
            # the authorizing grant id must live here for auditors to
            # associate a re-identification with its grant.
            f"patient:{body.patient_token}:grant:{grant['id']}",
            {"grant_id": str(grant["id"]),
             "expires_at": grant["expires_at"].isoformat()
             if hasattr(grant["expires_at"], "isoformat")
             else grant["expires_at"]},
        )

    # KMS decrypt is blocking — keep it off the event loop. Done outside
    # the DB transaction so a slow KMS does not hold a pooled connection.
    kms = kms_mod.get_kms(settings)
    plaintext = await asyncio.to_thread(
        kms_mod.decrypt_payload, kms, bytes(vault["encrypted_payload"])
    )
    try:
        patient = json.loads(plaintext)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Vault payload is not valid JSON",
        ) from exc
    return {
        "patient_token": body.patient_token,
        "grant_id": str(grant["id"]),
        "patient": patient,
    }
