"""Drift monitoring endpoint — compares recent scoring traffic against
the training baseline (models/sepsis_baseline.json)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.score import get_auditor
from app.auth.oidc import Principal, require_role
from app.config import Settings, get_settings
from app.services import drift as drift_mod
from app.services.score_audit import ScoreAuditStore

router = APIRouter()


@router.get("/drift/sepsis")
async def sepsis_drift(
    window: int = Query(default=500, ge=10, le=5000),
    principal: Principal = Depends(require_role("clinician", "admin")),
    settings: Settings = Depends(get_settings),
    auditor: ScoreAuditStore = Depends(get_auditor),
) -> dict[str, Any]:
    """PSI/z-shift drift report over the caller's most recent `window`
    scoring-audit entries vs the ONNX training baseline."""
    try:
        baseline = drift_mod.load_baseline(settings.drift_baseline_path or None)
    except FileNotFoundError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)
        ) from exc

    windowed = await auditor.recent(principal.tenant_id, window)

    report = drift_mod.compute_drift(
        windowed, baseline, min_samples=settings.drift_min_samples
    )
    report["window"] = window
    report["tenant_scoped"] = True
    return report
