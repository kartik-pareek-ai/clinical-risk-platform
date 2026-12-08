"""Synchronous Tier-A scoring endpoint.

POST /api/v1/score — real-time sepsis risk scoring for the 4-vital SAS
contract. Complements the async FHIR ingest → worker pipeline: this is
the hot path for callers that already hold a feature vector (e.g. an
EHR integration or the clinical dashboard's manual-entry form).
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.auth.oidc import Principal, require_role
from app.config import Settings, get_settings
from app.sas.hot_path import HotPathScorer, SyncScorer
from app.services.score_audit import PostgresScoreAuditor, ScoreAuditor, ScoreAuditStore

router = APIRouter()

# Accepted request keys → canonical SAS column names. Patient_token is
# echoed back and audited but never scored.
_KEY_ALIASES = {
    "spo2": "SPO2", "SPO2": "SPO2",
    "systolic_bp": "SYSTOLIC_BP", "SYSTOLIC_BP": "SYSTOLIC_BP",
    "sbp": "SYSTOLIC_BP",
    "temperature": "TEMPERATURE", "TEMPERATURE": "TEMPERATURE",
    "temp": "TEMPERATURE",
    "wbc": "WBC", "WBC": "WBC",
}


_SCORER_LOCK = threading.Lock()


def get_scorer(request: Request) -> SyncScorer:
    scorer = getattr(request.app.state, "tier_a_scorer", None)
    if scorer is not None:
        return scorer
    # Double-checked locking: concurrent first requests must not each
    # construct their own scorer/sessions. The hot-path router picks
    # Tier-B (Viya) or Tier-A (ONNX) per HOT_PATH_SCORER.
    with _SCORER_LOCK:
        scorer = getattr(request.app.state, "hot_path_scorer", None)
        if scorer is None:
            settings = get_settings()
            scorer = HotPathScorer(settings)
            request.app.state.hot_path_scorer = scorer
        return scorer


def get_auditor(settings: Settings = Depends(get_settings)) -> ScoreAuditStore:
    if settings.score_audit_backend == "jsonl":
        return ScoreAuditor(settings.score_audit_log_path)
    return PostgresScoreAuditor()


def _normalize(payload: dict[str, Any]) -> dict[str, Any]:
    vitals: dict[str, Any] = {}
    patient_token = payload.get("patient_token")
    for key, value in payload.items():
        canonical = _KEY_ALIASES.get(str(key).lower())
        if canonical:
            vitals[canonical] = value
    return {"vitals": vitals, "patient_token": patient_token}


@router.post("/score")
async def score_patient(
    request: Request,
    principal: Principal = Depends(require_role("clinician", "admin", "integration")),
    scorer: SyncScorer = Depends(get_scorer),
    auditor: ScoreAuditStore = Depends(get_auditor),
) -> dict[str, Any]:
    # Stream-read with a hard byte cap — a score request is a handful of
    # vitals, so anything large is either abuse or a mistake.
    from app.fhir.validator import MAX_PAYLOAD_BYTES

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_PAYLOAD_BYTES:
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Payload too large"
            )
        chunks.append(chunk)
    try:
        payload = json.loads(b"".join(chunks))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Body must be a JSON object")

    normalized = _normalize(payload)
    vitals = normalized["vitals"]

    if not scorer.available:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "No scoring tier available",
        )

    # Inference (incl. lazy session init) is synchronous CPU work — keep
    # it off the event loop so other requests aren't blocked.
    result = await asyncio.to_thread(scorer.score, vitals)
    request_id = uuid.uuid4().hex

    await auditor.record({
        "request_id": request_id,
        "actor": principal.sub,
        "tenant_id": principal.tenant_id,
        "patient_token": normalized["patient_token"],
        "input_vitals": vitals,
        "model_id": result.get("model_id"),
        "model_version": result.get("model_version"),
        "p_sepsis_onset1": result.get("P_SEPSIS_ONSET1"),
        "tier_a_alert": result.get("TIER_A_ALERT"),
        "fallback": result.get("fallback", False),
        "fallback_reason": result.get("fallback_reason"),
        "latency_ms": result.get("latency_ms"),
    })

    return {
        "request_id": request_id,
        "patient_token": normalized["patient_token"],
        **result,
    }
