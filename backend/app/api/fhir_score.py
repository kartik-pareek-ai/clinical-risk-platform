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
import hashlib
import json
import re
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


_ABSOLUTE_PATIENT_RE = re.compile(r"^https?://[^/]+(?:/[^\s]*)?/Patient/[^/\s]+$")


def _subject_ref(obs: dict[str, Any]) -> str | None:
    """Resolve the Observation's patient identity.

    Returns the reference string for relative ``Patient/{id}``, absolute
    ``https://host/fhir/Patient/{id}`` (full URL kept — distinct bases are
    distinct patients), and contained ``#id`` references. Raises 422 for
    references that do not identify a Patient so distinct subjects can
    never silently merge into one anonymous assessment.
    """
    subject = obs.get("subject")
    if not isinstance(subject, dict):
        return None
    ref = subject.get("reference")
    if not isinstance(ref, str) or not ref:
        return None
    if ref.startswith("Patient/") or ref.startswith("#") or _ABSOLUTE_PATIENT_RE.match(ref):
        return ref
    raise HTTPException(
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        f"Unsupported Observation.subject.reference: {ref!r}",
    )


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


def _patient_fhir_id(ref: str) -> str:
    """Extract the patient identifier from a relative or absolute
    FHIR reference (contained ``#id`` refs are handled separately)."""
    tail = ref.rsplit("/Patient/", 1)
    if len(tail) == 2:
        return tail[1]
    if ref.startswith("Patient/"):
        return ref.split("/", 1)[1]
    return ref


def _contained_patient(obs: dict[str, Any], ref: str) -> dict[str, Any]:
    """Resolve a ``#fragment`` subject to the Patient resource contained
    inside this Observation. Raises 422 when the fragment is dangling."""
    frag_id = ref[1:]
    for res in obs.get("contained") or []:
        if (
            isinstance(res, dict)
            and res.get("resourceType") == "Patient"
            and res.get("id") == frag_id
        ):
            return res
    raise HTTPException(
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        f"Contained patient reference {ref!r} not found in Observation",
    )


def _canonical(resource: dict[str, Any]) -> str:
    return json.dumps(resource, sort_keys=True, separators=(",", ":"), default=str)


_LOCAL_REF_KEYS = {"reference", "canonical", "valueCanonical"}


def _local_refs(node: Any) -> list[str]:
    """Collect ``#fragment`` local references (Reference.reference and
    canonical forms like ``canonical`` / ``valueCanonical``) anywhere
    inside a resource."""
    refs: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _LOCAL_REF_KEYS and isinstance(value, str) and value.startswith("#"):
                refs.append(value)
            else:
                refs.extend(_local_refs(value))
    elif isinstance(node, list):
        for item in node:
            refs.extend(_local_refs(item))
    return refs


def _contained_closure(obs: dict[str, Any], frag_id: str) -> list[dict[str, Any]]:
    """The subject Patient plus its transitive ``#``-dependencies from
    THIS Observation's ``contained`` array.

    FHIR contained references are container-local: resources are only
    ever drawn from a single source container, so local ids can never
    collide across Observations. Resources referenced solely by
    discarded Observation fields (e.g. ``performer``) are excluded —
    FHIR dom-3 forbids unreferenced contained resources.
    """
    by_id: dict[str, dict[str, Any]] = {}
    for res in obs.get("contained") or []:
        if isinstance(res, dict) and isinstance(res.get("id"), str):
            by_id[res["id"]] = res
    seed = by_id.get(frag_id)
    if seed is None or seed.get("resourceType") != "Patient":
        return []
    included: dict[tuple[Any, Any], dict[str, Any]] = {}
    queue = [seed]
    while queue:
        res = queue.pop()
        key = (res.get("resourceType"), res.get("id"))
        if key in included:
            continue
        included[key] = res
        for ref in _local_refs(res):
            dep = by_id.get(ref[1:])
            if dep is not None:
                dep_key = (dep.get("resourceType"), dep.get("id"))
                if dep_key not in included:
                    queue.append(dep)
    return list(included.values())


def _contained_identity(
    obs: dict[str, Any], patient: dict[str, Any], ref: str
) -> str:
    """Identity for a contained (``#fragment``) patient.

    A contained Patient's ``identifier`` is a trusted cross-resource
    identity — the same identifier in different Observations is the same
    real patient. Without one, the identity is scoped to the containing
    Observation (its ``id``, or a content hash when absent) so two
    different patients that happen to carry identical contained
    resources can never merge.
    """
    for ident in patient.get("identifier") or []:
        if isinstance(ident, dict):
            value = ident.get("value")
            # Whitespace-only values are not identifiers — fall through
            # to container scoping rather than merging unrelated patients.
            if isinstance(value, str) and value.strip():
                system = ident.get("system") or ""
                # Canonical JSON pair — no delimiter ambiguity between
                # (system, value) tuples.
                pair = json.dumps([system, value], separators=(",", ":"))
                return f"patient-id:{pair}"
    container = obs.get("id")
    if not isinstance(container, str) or not container:
        container = hashlib.sha256(_canonical(obs).encode()).hexdigest()[:16]
    return f"obs:{container}:{ref}"


def _group_identity(obs: dict[str, Any]) -> dict[str, Any]:
    """Resolve one Observation's subject to a stable patient group.

    Returns ``{key, ref, identity}`` where ``key`` groups observations,
    ``ref`` is echoed as ``patient_ref`` and used as the
    RiskAssessment subject, and ``identity`` is the string fed to the
    HMAC patient-token derivation. Contained resources are collected
    separately by the caller for RiskAssessment carriage.

    Identity rules:
    - ``Patient/{id}``        → bare id (matches the ingest pipeline token)
    - absolute ``…/Patient/x`` → the FULL URL, so the same id on
      different FHIR bases yields different tokens
    - ``#frag``               → scoped to the containing Observation
      (FHIR contained references are container-local), UNLESS the
      contained Patient carries an ``identifier`` — a trusted
      cross-resource identity that legitimately merges the same real
      patient across Observations
    """
    ref = _subject_ref(obs)
    assert ref is not None  # subjectless rejected by caller
    if ref.startswith("#"):
        patient = _contained_patient(obs, ref)
        identity = _contained_identity(obs, patient, ref)
        return {"key": identity, "ref": ref, "identity": identity}
    if ref.startswith(("http://", "https://")):
        return {"key": ref, "ref": ref, "identity": ref}
    return {"key": ref, "ref": ref, "identity": _patient_fhir_id(ref)}


def _qualitative_risk(p1: float, threshold: float) -> str:
    if p1 >= threshold:
        return "high"
    if p1 >= 0.2:
        return "moderate"
    return "low"


def _risk_assessment(
    *,
    patient_ref: str,
    contained: list[dict[str, Any]] | None,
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
        # RiskAssessment.subject is required by FHIR R4 — subjectless
        # requests are rejected before scoring, so this is always set.
        "subject": {"reference": patient_ref},
    }
    if contained:
        # A "#fragment" subject only resolves inside its container —
        # carry every contained resource the Patient may reference
        # (e.g. managingOrganization) so local refs stay valid.
        assessment["contained"] = contained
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

    # Every scored Observation must identify its patient — a subjectless
    # reading cannot produce a valid FHIR RiskAssessment and must not be
    # silently merged into an anonymous group.
    subjectless = sum(1 for obs in observations if _subject_ref(obs) is None)
    if subjectless:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"{subjectless} Observation(s) lack a Patient subject reference",
        )

    # Group Observations by resolved patient identity. Contained
    # ("#fragment") subjects are keyed by their Patient resource content
    # and scoped to it — equal fragments in different Observations are
    # different patients unless the embedded Patient is identical.
    groups: dict[str, dict[str, Any]] = {}
    for obs in observations:
        ident = _group_identity(obs)
        # source_obs is the container that owns this group's "#frag"
        # subject — contained resources are only ever resolved within
        # a single FHIR container (their local id namespace).
        group = groups.setdefault(
            ident["key"], {**ident, "observations": [], "source_obs": obs}
        )
        group["observations"].append(obs)

    if not scorer.available:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Tier-A scoring model unavailable",
        )

    request_id = uuid.uuid4().hex
    threshold = getattr(scorer, "alert_threshold", 0.5)
    assessments: list[dict[str, Any]] = []

    for index, group in enumerate(groups.values()):
        obs_list = group["observations"]
        patient_ref = group["ref"]
        contained = (
            _contained_closure(group["source_obs"], patient_ref[1:])
            if patient_ref.startswith("#")
            else None
        ) or None
        features = build_feature_vector(obs_list)
        vitals = {
            sas_name: features[lower_name]
            for lower_name, sas_name in _SAS_VITAL_MAP.items()
            if lower_name in features
        }
        patient_token = tokenizer.patient_token(
            principal.tenant_id, group["identity"], secret
        )

        result = await asyncio.to_thread(scorer.score, vitals)

        await auditor.record({
            "request_id": request_id,
            "endpoint": "fhir_score",
            "actor": principal.sub,
            "tenant_id": principal.tenant_id,
            "patient_token": patient_token,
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
                contained=contained,
                result=result,
                request_id=request_id,
                index=index,
                threshold=threshold,
            ),
        })

    return {"request_id": request_id, "assessments": assessments}
