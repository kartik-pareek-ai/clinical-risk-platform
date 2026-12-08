"""FHIR R4 Bundle ingest endpoint.

Validates the bundle, tokenizes PHI, persists de-identified resources,
enqueues scoring work, and writes hash-chained audit events. Returns 202 —
scoring is asynchronous by design (micro-batch on CAS).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.auth.oidc import Principal, require_role
from app.config import Settings, get_settings
from app.db.pool import tenant_conn
from app.fhir.validator import FhirValidationError, validate_bundle
from app.sas.feature_contract import SEPSIS_FEATURES
from app.security import kms as kms_mod
from app.security import tokenizer
from app.services import ingest as ingest_svc

router = APIRouter()


@router.post("/fhir/ingest", status_code=status.HTTP_202_ACCEPTED)
async def ingest_bundle(
    request: Request,
    principal: Principal = Depends(require_role("clinician", "admin", "integration")),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    # Stream-read with a hard byte cap — never buffer an unbounded body.
    from app.fhir.validator import MAX_PAYLOAD_BYTES

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_PAYLOAD_BYTES:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Payload too large")
        chunks.append(chunk)
    body = b"".join(chunks)
    try:
        bundle = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid JSON body") from exc

    try:
        resources = validate_bundle(bundle)
    except FhirValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

    # Build patient token map: FHIR Patient.id → tenant-scoped token.
    secret = settings.phi_token_secret
    if settings.is_production and not secret:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "PHI_TOKEN_SECRET not configured")
    if not secret:
        secret = settings.local_kek or "dev-token-secret"
    patient_map: dict[str, str] = {}
    kms = kms_mod.get_kms(settings)

    # Token is a deterministic HMAC — any resource referencing
    # "Patient/{fhir_id}" resolves to the same token even when the Patient
    # resource itself is not in this bundle.
    all_patient_refs = {res.patient_ref for res in resources if res.patient_ref}
    for ref in all_patient_refs:
        patient_map[ref] = tokenizer.patient_token(principal.tenant_id, ref, secret)

    # De-identified feature vectors per patient token, computed at ingest
    # while raw Observation JSON is still in memory (it is never persisted).
    from app.fhir.features import build_feature_vector

    obs_by_patient: dict[str, list[dict[str, Any]]] = {}
    for res in resources:
        if res.resource_type == "Observation" and res.patient_ref:
            tok = patient_map.get(res.patient_ref)
            if tok:
                obs_by_patient.setdefault(tok, []).append(res.raw)
    features_map = {
        tok: {key: value for key, value in build_feature_vector(obs).items() if key in SEPSIS_FEATURES}
        for tok, obs in obs_by_patient.items()
    }

    # De-identified, HMAC-signed work envelope — committed to the outbox in
    # the SAME transaction as the clinical state, then relayed to Redis.
    from app.security import envelope as envelope_mod

    work_secret = settings.work_envelope_secret
    if settings.is_production and not work_secret:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "WORK_ENVELOPE_SECRET not configured")
    if not work_secret:
        work_secret = "dev-envelope-secret"

    event_id = uuid.uuid4().hex
    scoring_event = {
        "event_id": event_id,
        "patient_tokens": sorted(set(patient_map.values())),
        "features": features_map,
        "resource_types": sorted({r.resource_type for r in resources}),
    }
    signed = envelope_mod.sign_envelope(work_secret, scoring_event)
    outbox_payload = {
        "stream": ingest_svc.stream_name(principal.tenant_id),
        "envelope": signed,
    }

    async with tenant_conn(principal.tenant_id) as conn:
        counts = await ingest_svc.persist_bundle(
            conn, settings, principal.tenant_id, principal.sub, resources, patient_map
        )
        # Encrypt Patient resources into the PHI vault (PHI plane).
        for res in resources:
            if res.resource_type == "Patient":
                await ingest_svc.store_phi_payload(
                    conn, kms, principal.tenant_id,
                    patient_map[res.patient_ref], res.raw,
                )
        await ingest_svc.audit_event(
            conn, principal.tenant_id, principal.sub, "fhir.ingest", event_id,
            {"bundle_type": bundle.get("type"), "resources": len(resources), **counts},
        )
        # Transactional outbox — the queue event cannot be lost between
        # commit and publish.
        await ingest_svc.write_outbox(
            conn, principal.tenant_id, "scoring.request", outbox_payload
        )

    return {
        "event_id": event_id,
        "status": "accepted",
        "resources_received": len(resources),
        "resources_inserted": counts["inserted"],
        "duplicates_skipped": counts["skipped_duplicates"],
    }
