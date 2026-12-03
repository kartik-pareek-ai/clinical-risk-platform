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
    # read_tail parses only the file tail; 64 MiB comfortably covers
    # `window` entries even with large FHIR vitals payloads.
    entries = await asyncio.to_thread(auditor.read_tail, 64 * 1024 * 1024)
    tenant_entries = [
        e for e in entries if e.get("tenant_id") == principal.tenant_id
    ]
    tenant_entries.sort(key=lambda e: str(e.get("ts", "")))
    windowed = tenant_entries[-window:]

    report = drift_mod.compute_drift(
        windowed, baseline, min_samples=settings.drift_min_samples
    )
    report["window"] = window
    report["tenant_scoped"] = True
    return report
