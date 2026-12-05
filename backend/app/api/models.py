"""Model registry API — champion/challenger lifecycle for scoring models.

Backs the previously dead `model_registry` table (gap-analysis B3/V3/X3):
versions are registered per tenant, exactly one champion per
(model_id, task) serves production scoring, and promote/rollback are
atomic, audited operations.

All mutations append to the hash-chained audit_log via audit_append()
so model lineage is tamper-evident (21 CFR Part 11 posture).
"""

from __future__ import annotations

import json
from typing import Any, Literal

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.auth.oidc import Principal, require_role
from app.db.pool import tenant_conn
from app.security.audit import AuditEvent, append_audit

router = APIRouter()

Task = Literal["sepsis_early_warning", "readmission_30d"]

_COLS = """
    id, model_id, version, task, champion_flag, challenger_flag,
    promoted_at, metrics, artifact_uri, created_at
"""


class ModelRegister(BaseModel):
    model_id: str = Field(min_length=1, max_length=128)
    version: str = Field(min_length=1, max_length=64)
    task: Task
    artifact_uri: str | None = Field(default=None, max_length=512)
    metrics: dict[str, Any] = Field(default_factory=dict)
    champion: bool = False
    challenger: bool = False


class PromoteBody(BaseModel):
    version: str = Field(min_length=1, max_length=64)
    task: Task


def _row(r: Any) -> dict[str, Any]:
    d = dict(r)
    m = d.get("metrics")
    if isinstance(m, str):
        try:
            d["metrics"] = json.loads(m)
        except json.JSONDecodeError:
            d["metrics"] = {}
    return d


async def _audit(
    conn: Any, tenant_id: str, actor: str, action: str, obj: str,
    payload: dict[str, Any],
) -> None:
    await append_audit(
        conn,
        AuditEvent(
            tenant_id=tenant_id,
            actor=actor,
            action=action,
            object_ref=obj,
            payload=payload,
        ),
    )


async def _promote(
    conn: Any, tenant_id: str, actor: str,
    model_id: str, version: str, task: str,
) -> dict[str, Any]:
    """Atomically make `version` the champion for (model_id, task).

    Runs inside the caller's tenant_conn transaction: the demote +
    promote pair either both commit or neither does, so a crash cannot
    leave zero or two champions."""
    await conn.execute(
        """
        UPDATE model_registry
        SET champion_flag = false, challenger_flag = false
        WHERE tenant_id = $1 AND model_id = $2 AND task = $3
          AND champion_flag
        """,
        tenant_id, model_id, task,
    )
    try:
        row = await conn.fetchrow(
            f"""
            UPDATE model_registry
            SET champion_flag = true, promoted_at = now()
            WHERE tenant_id = $1 AND model_id = $2 AND version = $3 AND task = $4
            RETURNING {_COLS}
            """,
            tenant_id, model_id, version, task,
        )
    except asyncpg.UniqueViolationError as exc:
        # model_registry_one_champion: a concurrent promotion committed
        # first. The whole tenant_conn transaction rolls back, so the
        # demote above is undone too — no zero/two-champion window.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Concurrent promotion in progress for {model_id} ({task}); retry",
        ) from exc
    if row is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"Model version not registered: {model_id}@{version} ({task})",
        )
    await _audit(
        conn, tenant_id, actor, "model.promoted",
        f"model:{model_id}:{version}",
        {"model_id": model_id, "version": version, "task": task},
    )
    return _row(row)


@router.get("/models")
async def list_models(
    task: Task | None = Query(default=None),
    model_id: str | None = Query(default=None, max_length=128),
    principal: Principal = Depends(require_role("admin", "auditor")),
) -> dict[str, Any]:
    async with tenant_conn(principal.tenant_id) as conn:
        rows = await conn.fetch(
            f"""
            SELECT {_COLS} FROM model_registry
            WHERE tenant_id = $1
              AND ($2::text IS NULL OR task = $2)
              AND ($3::text IS NULL OR model_id = $3)
            ORDER BY model_id, task, created_at DESC
            """,
            principal.tenant_id, task, model_id,
        )
    return {"models": [_row(r) for r in rows], "count": len(rows)}


@router.post("/models", status_code=status.HTTP_201_CREATED)
async def register_model(
    body: ModelRegister,
    principal: Principal = Depends(require_role("admin")),
) -> dict[str, Any]:
    async with tenant_conn(principal.tenant_id) as conn:
        # `task` is immutable per (model_id, version): re-registering a
        # champion under a different task would move the champion flag
        # into a group it was never promoted for.
        existing = await conn.fetchrow(
            """
            SELECT task FROM model_registry
            WHERE tenant_id = $1 AND model_id = $2 AND version = $3
            """,
            principal.tenant_id, body.model_id, body.version,
        )
        if existing is not None and existing["task"] != body.task:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"{body.model_id}@{body.version} is already registered "
                f"under task '{existing['task']}'",
            )
        row = await conn.fetchrow(
            f"""
            INSERT INTO model_registry
                (tenant_id, model_id, version, task, champion_flag,
                 challenger_flag, artifact_uri, metrics)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb)
            ON CONFLICT (tenant_id, model_id, version) DO UPDATE
            SET artifact_uri = EXCLUDED.artifact_uri,
                metrics = EXCLUDED.metrics,
                challenger_flag = EXCLUDED.challenger_flag
            WHERE model_registry.task = EXCLUDED.task
            RETURNING {_COLS}
            """,
            principal.tenant_id, body.model_id, body.version, body.task,
            False, body.challenger, body.artifact_uri,
            json.dumps(body.metrics),
        )
        if row is None:
            # Lost a registration race: the row was inserted concurrently
            # under a different task. The WHERE clause refused the update.
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"{body.model_id}@{body.version} is already registered "
                "under a different task",
            )
        await _audit(
            conn, principal.tenant_id, principal.sub, "model.registered",
            f"model:{body.model_id}:{body.version}",
            {"model_id": body.model_id, "version": body.version,
             "task": body.task},
        )
        result = _row(row)
        if body.champion:
            result = await _promote(
                conn, principal.tenant_id, principal.sub,
                body.model_id, body.version, body.task,
            )
    return result


@router.post("/models/{model_id}/promote")
async def promote_model(
    model_id: str,
    body: PromoteBody,
    principal: Principal = Depends(require_role("admin")),
) -> dict[str, Any]:
    async with tenant_conn(principal.tenant_id) as conn:
        return await _promote(
            conn, principal.tenant_id, principal.sub,
            model_id, body.version, body.task,
        )


@router.post("/models/{model_id}/rollback")
async def rollback_model(
    model_id: str,
    task: Task = Query(...),
    principal: Principal = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Re-promote the most recently promoted non-champion version —
    the standard 'undo the last promotion' operation."""
    async with tenant_conn(principal.tenant_id) as conn:
        champion = await conn.fetchrow(
            f"""
            SELECT {_COLS} FROM model_registry
            WHERE tenant_id = $1 AND model_id = $2 AND task = $3
              AND champion_flag
            FOR UPDATE
            """,
            principal.tenant_id, model_id, task,
        )
        if champion is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"No champion registered for {model_id} ({task})",
            )
        prev = await conn.fetchrow(
            f"""
            SELECT {_COLS} FROM model_registry
            WHERE tenant_id = $1 AND model_id = $2 AND task = $3
              AND NOT champion_flag
              AND promoted_at IS NOT NULL
            ORDER BY promoted_at DESC, created_at DESC
            LIMIT 1
            FOR UPDATE
            """,
            principal.tenant_id, model_id, task,
        )
        if prev is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"No previous version to roll back to for {model_id} ({task})",
            )
        result = await _promote(
            conn, principal.tenant_id, principal.sub,
            model_id, prev["version"], task,
        )
        await _audit(
            conn, principal.tenant_id, principal.sub, "model.rolled_back",
            f"model:{model_id}:{prev['version']}",
            {"model_id": model_id, "from_version": champion["version"],
             "to_version": prev["version"], "task": task},
        )
    return result
