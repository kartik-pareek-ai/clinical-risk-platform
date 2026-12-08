"""FHIR R4 Bundle structural validation.

Phase 0 implements whitelist + structural checks. Full StructureDefinition
conformance validation against the FHIR spec is layered on in Phase 1
(fhir.resources / HAPI validator) — the contract boundary stays identical.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

SUPPORTED_RESOURCES = {
    "Patient",
    "Observation",
    "DiagnosticReport",
    "Encounter",
    "MedicationRequest",
    "MedicationStatement",
    "Condition",
    "Procedure",
    "DocumentReference",
}

MAX_BUNDLE_ENTRIES = 500
MAX_PAYLOAD_BYTES = 5 * 1024 * 1024


class FhirValidationError(ValueError):
    pass


@dataclass(frozen=True)
class ValidatedResource:
    resource_type: str
    fhir_id: str
    version_id: str | None
    patient_ref: str | None
    canonical_json: str
    resource_hash: str
    raw: dict[str, Any] = field(repr=False)


def _canonical_json(resource: dict[str, Any]) -> str:
    return json.dumps(resource, sort_keys=True, separators=(",", ":"), default=str)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _patient_ref(resource: dict[str, Any]) -> str | None:
    subject = resource.get("subject") or {}
    ref = subject.get("reference") if isinstance(subject, dict) else None
    if isinstance(ref, str) and ref.startswith("Patient/"):
        return ref.split("/", 1)[1]
    patient = resource.get("patient")
    if isinstance(patient, dict):
        ref = patient.get("reference")
        if isinstance(ref, str) and ref.startswith("Patient/"):
            return ref.split("/", 1)[1]
    if resource.get("resourceType") == "Patient":
        return resource.get("id")
    return None


def validate_bundle(bundle: dict[str, Any]) -> list[ValidatedResource]:
    if not isinstance(bundle, dict):
        raise FhirValidationError("Bundle must be a JSON object")
    if bundle.get("resourceType") != "Bundle":
        raise FhirValidationError("resourceType must be 'Bundle'")
    entries = bundle.get("entry")
    if not isinstance(entries, list) or not entries:
        raise FhirValidationError("Bundle.entry must be a non-empty list")
    if len(entries) > MAX_BUNDLE_ENTRIES:
        raise FhirValidationError(f"Bundle exceeds {MAX_BUNDLE_ENTRIES} entries")

    validated: list[ValidatedResource] = []
    seen: set[tuple[str, str, str | None]] = set()

    for i, entry in enumerate(entries):
        resource = entry.get("resource") if isinstance(entry, dict) else None
        if not isinstance(resource, dict):
            raise FhirValidationError(f"entry[{i}].resource missing or invalid")
        rtype = resource.get("resourceType")
        if not isinstance(rtype, str) or rtype not in SUPPORTED_RESOURCES:
            raise FhirValidationError(f"entry[{i}]: unsupported resourceType '{rtype}'")
        rid = resource.get("id")
        if not isinstance(rid, str) or not rid:
            raise FhirValidationError(f"entry[{i}]: resource.id required")
        meta = resource.get("meta") if isinstance(resource.get("meta"), dict) else {}
        version_id = meta.get("versionId") if isinstance(meta.get("versionId"), str) else None

        key = (rtype, rid, version_id)
        if key in seen:
            continue  # intra-bundle duplicate — idempotent skip
        seen.add(key)

        canonical = _canonical_json(resource)
        validated.append(
            ValidatedResource(
                resource_type=rtype,
                fhir_id=rid,
                version_id=version_id,
                patient_ref=_patient_ref(resource),
                canonical_json=canonical,
                resource_hash=_sha256(canonical),
                raw=resource,
            )
        )
    return validated


def payload_size_ok(raw_body: bytes) -> bool:
    return len(raw_body) <= MAX_PAYLOAD_BYTES
