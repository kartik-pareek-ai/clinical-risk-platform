"""FHIR R4 synchronous scoring endpoint.

POST /api/v1/fhir/score — accepts a FHIR R4 ``Bundle`` or a single
``Observation`` resource carrying LOINC-coded vitals, maps them onto the
4-vital Tier-A SAS contract, scores synchronously, audits the request,
and returns a FHIR ``RiskAssessment`` plus the raw SAS output schema.

This complements ``/fhir/ingest`` (async pipeline): scoring callers get
an immediate, standards-shaped clinical response.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.api.score import get_auditor, get_scorer
from app.auth.oidc import Principal, require_role
from app.config import Settings, get_settings
from app.fhir.features import build_feature_vector
from app.fhir.validator import MAX_PAYLOAD_BYTES
from app.sas.tier_a import TierAScorer
from app.security import tokenizer
from app.services.score_audit import ScoreAuditor

router = APIRouter()

# Lowercase feature names → canonical SAS contract columns.
_SAS_VITAL_MAP = {
    "spo2": "SPO2",
    "systolic_bp": "SYSTOLIC_BP",
    "temperature": "TEMPERATURE",
    "wbc": "WBC",
}

_FHIR_SYSTEM = "https://clinical-risk-platform/sas"
_PROBABILITY_SYSTEM = "http://terminology.hl7.org/CodeSystem/risk-assessment-probability"


def _subject_ref(obs: dict[str, Any]) -> str | None:
    subject = obs.get("subject")
    if isinstance(subject, dict):
        ref = subject.get("reference")
        if isinstance(ref, str) and ref.startswith("Patient/"):
            return ref
    return None


def _extract_observations(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rtype = payload.get("resourceType")
    if rtype == "Observation":
        return [payload]
    if rtype == "Bundle":
        entries = payload.get("entry")
        if not isinstance(entries, list):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Bundle.entry must be a list",
            )
        observations = []
        for entry in entries:
            resource = entry.get("resource") if isinstance(entry, dict) else None
            if isinstance(resource, dict) and resource.get("resourceType") == "Observation":
                observations.append(resource)
        return observations
    raise HTTPException(
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        "Body must be a FHIR R4 Observation or Bundle resource",
    )


def _patient_fhir_id(ref: str | None) -> str | None:
    if ref and ref.startswith("Patient/"):
        return ref.split("/", 1)[1]
    return None


def _qualitative_risk(p1: float, threshold: float) -> str:
    if p1 >= threshold:
        return "high"
    if p1 >= 0.2:
        return "moderate"
    return "low"


def _risk_assessment(
    *,
    patient_ref: str | None,
    result: dict[str, Any],
    request_id: str,
    index: int,
    threshold: float,
) -> dict[str, Any]:
    p1 = float(result.get("P_SEPSIS_ONSET1") or 0.0)
    alert = bool(result.get("TIER_A_ALERT"))
    rationale = (
        f"P(SEPSIS_ONSET=1)={p1:.4f}; TIER_A_ALERT={str(alert).lower()}"
    )
    if result.get("fallback"):
        rationale += f"; fallback priors used ({result.get('fallback_reason')})"
    assessment: dict[str, Any] = {
        "resourceType": "RiskAssessment",
        "id": f"ra-{request_id[:12]}-{index}",
        "status": "final",
        "code": {
            "text": "Tier-A sepsis onset risk",
            "coding": [{
                "system": _FHIR_SYSTEM,
                "code": "TIER_A_SEPSIS_ONSET_RISK",
                "display": "Tier-A sepsis onset risk (4-vital SAS contract)",
            }],
        },
        "occurrenceDateTime": datetime.now(timezone.utc).isoformat(),
        "prediction": [{
            "outcome": {
                "coding": [{
                    "system": _FHIR_SYSTEM,
                    "code": "SEPSIS_ONSET",
                    "display": "Sepsis onset",
                }],
            },
            "probabilityDecimal": round(p1, 6),
            "qualitativeRisk": {
                "coding": [{
                    "system": _PROBABILITY_SYSTEM,
                    "code": _qualitative_risk(p1, threshold),
                }],
            },
            "rationale": rationale,
        }],
    }
    if patient_ref:
        assessment["subject"] = {"reference": patient_ref}
    return assessment


@router.post("/fhir/score")
async def fhir_score(
    request: Request,
    principal: Principal = Depends(require_role("clinician", "admin", "integration")),
    scorer: TierAScorer = Depends(get_scorer),
    auditor: ScoreAuditor = Depends(get_auditor),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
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

    observations = _extract_observations(payload)
    if not observations:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "No Observation resources found in the request",
        )

    secret = settings.phi_token_secret
    if settings.is_production and not secret:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "PHI_TOKEN_SECRET not configured"
        )
    if not secret:
        secret = settings.local_kek or "dev-token-secret"

    # Group Observations by referenced patient; unreferenced vitals are
    # scored as a single anonymous assessment.
    by_patient: dict[str | None, list[dict[str, Any]]] = {}
    for obs in observations:
        by_patient.setdefault(_subject_ref(obs), []).append(obs)

    if not scorer.available:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Tier-A scoring model unavailable",
        )

    request_id = uuid.uuid4().hex
    threshold = getattr(scorer, "alert_threshold", 0.5)
    assessments: list[dict[str, Any]] = []

    for index, (patient_ref, obs_list) in enumerate(by_patient.items()):
        features = build_feature_vector(obs_list)
        vitals = {
            sas_name: features[lower_name]
            for lower_name, sas_name in _SAS_VITAL_MAP.items()
            if lower_name in features
        }
        fhir_id = _patient_fhir_id(patient_ref)
        patient_token = (
            tokenizer.patient_token(principal.tenant_id, fhir_id, secret)
            if fhir_id
            else None
        )

        result = await asyncio.to_thread(scorer.score, vitals)

        await auditor.record({
            "request_id": request_id,
            "endpoint": "fhir_score",
            "actor": principal.sub,
            "tenant_id": principal.tenant_id,
            "patient_token": patient_token,
            "fhir_patient_ref": patient_ref,
            "input_vitals": vitals,
            "model_id": result.get("model_id"),
            "model_version": result.get("model_version"),
            "p_sepsis_onset1": result.get("P_SEPSIS_ONSET1"),
            "tier_a_alert": result.get("TIER_A_ALERT"),
            "fallback": result.get("fallback", False),
            "fallback_reason": result.get("fallback_reason"),
            "latency_ms": result.get("latency_ms"),
        })

        assessments.append({
            "patient_ref": patient_ref,
            "patient_token": patient_token,
            "input_vitals": vitals,
            "score": result,
            "risk_assessment": _risk_assessment(
                patient_ref=patient_ref,
                result=result,
                request_id=request_id,
                index=index,
                threshold=threshold,
            ),
        })

    return {"request_id": request_id, "assessments": assessments}
