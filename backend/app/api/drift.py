"""Drift monitoring endpoint — compares recent scoring traffic against
the training baseline (models/sepsis_baseline.json)."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.auth.oidc import Principal, require_role
from app.config import Settings, get_settings
from app.services import drift as drift_mod
from app.services.score_audit import ScoreAuditor

router = APIRouter()


@router.get("/drift/sepsis")
async def sepsis_drift(
    window: int = Query(default=500, ge=10, le=5000),
    principal: Principal = Depends(require_role("clinician", "admin")),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """PSI/z-shift drift report over the caller's most recent `window`
    scoring-audit entries vs the ONNX training baseline."""
    try:
        baseline = drift_mod.load_baseline(settings.drift_baseline_path or None)
    except FileNotFoundError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)
        ) from exc

    auditor = ScoreAuditor(settings.score_audit_log_path)
    # Scan backward until the tenant's `window` is collected (bounded
    # by a 256 MiB scan budget) — other tenants' traffic must not
    # displace this tenant's history.
    windowed = await asyncio.to_thread(
        auditor.read_tail_filtered,
        lambda e: e.get("tenant_id") == principal.tenant_id,
        window,
    )

    report = drift_mod.compute_drift(
        windowed, baseline, min_samples=settings.drift_min_samples
    )
    report["window"] = window
    report["tenant_scoped"] = True
    return report
