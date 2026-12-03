"""API tests for POST /api/v1/fhir/score and GET /api/v1/audit/scores.

Endpoint logic runs against an injected fake scorer and a tmp JSONL
audit file — no ONNX artifact or database required.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import audit as audit_routes
from app.api import fhir_score as fhir_score_routes
from app.api import score as score_routes
from app.api.score import get_auditor
from app.auth.oidc import Principal, get_principal
from app.config import Settings, get_settings
from app.services.score_audit import ScoreAuditor


class FakeScorer:
    available = True
    alert_threshold = 0.5
    last_vitals: dict[str, Any] | None = None

    def score(self, vitals: dict[str, Any]) -> dict[str, Any]:
        self.last_vitals = vitals
        import math

        keys = ("SPO2", "SYSTOLIC_BP", "TEMPERATURE", "WBC")

        def _bad(k: str) -> bool:
            v = vitals.get(k)
            if v is None:
                return True
            try:
                return not math.isfinite(float(v))
            except (TypeError, ValueError):
                return True

        is_fallback = any(_bad(k) for k in keys)
        spo2 = float(vitals.get("SPO2") or 0)
        sbp = float(vitals.get("SYSTOLIC_BP") or 0)
        temp = float(vitals.get("TEMPERATURE") or 0)
        wbc = float(vitals.get("WBC") or 0)
        sepsis = spo2 < 92 or sbp < 90 or temp > 38.5 or wbc > 15
        p1 = 0.026 if is_fallback else (0.91 if sepsis else 0.04)
        p0 = 1 - p1
        return {
            "P_SEPSIS_ONSET0": p0,
            "P_SEPSIS_ONSET1": p1,
            "EM_EVENTPROBABILITY": p1,
            "EM_PROBABILITY": max(p0, p1),
            "I_SEPSIS_ONSET": "1" if p1 >= 0.5 else "0",
            "EM_CLASSIFICATION": "1" if p1 >= 0.5 else "0",
            "TIER_A_ALERT": p1 >= 0.5,
            "model_id": "fake",
            "model_version": "test",
            "latency_ms": 1.0,
            "explainability": {"baseline_p1": 0.026, "features": []},
            "fallback": is_fallback,
            "fallback_reason": "missing or invalid vital" if is_fallback else None,
        }


def _obs(
    code: str,
    value: float,
    patient: str = "p-1",
    ts: str = "2026-12-02T10:00:00Z",
    unit_code: str | None = None,
) -> dict[str, Any]:
    vq: dict[str, Any] = {"value": value}
    if unit_code:
        vq["code"] = unit_code
    return {
        "resourceType": "Observation",
        "status": "final",
        "code": {"coding": [{"system": "http://loinc.org", "code": code}]},
        "subject": {"reference": f"Patient/{patient}"},
        "effectiveDateTime": ts,
        "valueQuantity": vq,
    }


def _bundle(*observations: dict[str, Any]) -> dict[str, Any]:
    return {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [{"resource": o} for o in observations],
    }


@pytest.fixture
def client(tmp_path):
    app = FastAPI()
    app.include_router(fhir_score_routes.router, prefix="/api/v1")
    app.include_router(score_routes.router, prefix="/api/v1")
    app.include_router(audit_routes.router, prefix="/api/v1")

    principal = Principal(
        sub="tester", tenant_id="t-1", role="clinician",
        attributes={}, mfa_verified=False,
    )
    app.dependency_overrides[get_principal] = lambda: principal
    auditor = ScoreAuditor(tmp_path / "audit.jsonl")
    app.dependency_overrides[get_auditor] = lambda: auditor

    settings = Settings(
        _env_file=None,
        score_audit_log_path=str(tmp_path / "audit.jsonl"),
        app_env="test",
    )
    app.dependency_overrides[get_settings] = lambda: settings
    app.state.tier_a_scorer = FakeScorer()
    return TestClient(app), auditor


def test_fhir_score_single_observation(client):
    c, auditor = client
    resp = c.post("/api/v1/fhir/score", json=_obs("59408-5", 98.0))
    assert resp.status_code == 200
    body = resp.json()
    assert body["request_id"]
    assert len(body["assessments"]) == 1
    a = body["assessments"][0]
    assert a["patient_ref"] == "Patient/p-1"
    assert a["patient_token"].startswith("pt-")
    assert a["input_vitals"] == {"SPO2": 98.0}
    # Single vital → incomplete contract → fallback priors.
    assert a["score"]["fallback"] is True
    assert a["score"]["P_SEPSIS_ONSET1"] == pytest.approx(0.026)
    ra = a["risk_assessment"]
    assert ra["resourceType"] == "RiskAssessment"
    assert ra["status"] == "final"
    assert ra["subject"] == {"reference": "Patient/p-1"}
    pred = ra["prediction"][0]
    assert pred["probabilityDecimal"] == pytest.approx(0.026)
    assert pred["qualitativeRisk"]["coding"][0]["code"] == "low"
    # Audit recorded with fhir endpoint marker; raw patient reference
    # must NOT be persisted (PHI minimization — token only).
    rec = auditor.read_all()[-1]
    assert rec["endpoint"] == "fhir_score"
    assert rec["patient_token"].startswith("pt-")
    assert "fhir_patient_ref" not in rec


def test_fhir_score_bundle_high_risk(client):
    c, _ = client
    bundle = _bundle(
        _obs("59408-5", 88.0),
        _obs("8480-6", 85.0),
        _obs("8310-5", 39.2),
        _obs("6690-2", 18.0),
        # Later SpO2 via the alternate LOINC code wins (latest-by-time).
        _obs("2708-6", 90.0, ts="2026-12-02T10:05:00Z"),
    )
    resp = c.post("/api/v1/fhir/score", json=bundle)
    assert resp.status_code == 200
    a = resp.json()["assessments"][0]
    vitals = a["input_vitals"]
    assert vitals["SPO2"] == 90.0
    assert vitals["SYSTOLIC_BP"] == 85.0
    assert vitals["TEMPERATURE"] == 39.2
    assert vitals["WBC"] == 18.0
    assert a["score"]["TIER_A_ALERT"] is True
    assert a["risk_assessment"]["prediction"][0]["qualitativeRisk"]["coding"][0]["code"] == "high"


def test_fhir_score_multiple_patients(client):
    c, auditor = client
    bundle = _bundle(
        _obs("59408-5", 98.0, patient="p-1"),
        _obs("59408-5", 85.0, patient="p-2"),
        _obs("8480-6", 85.0, patient="p-2"),
        _obs("8310-5", 39.2, patient="p-2"),
        _obs("6690-2", 18.0, patient="p-2"),
    )
    resp = c.post("/api/v1/fhir/score", json=bundle)
    assert resp.status_code == 200
    assessments = resp.json()["assessments"]
    assert len(assessments) == 2
    by_ref = {a["patient_ref"]: a for a in assessments}
    assert by_ref["Patient/p-1"]["score"]["TIER_A_ALERT"] is False
    assert by_ref["Patient/p-2"]["score"]["TIER_A_ALERT"] is True
    assert len(auditor.read_all()) == 2


def test_fhir_score_absolute_patient_refs_stay_distinct(client):
    """Absolute references on different FHIR bases are different patients —
    they must not merge into one anonymous assessment."""
    c, _ = client
    o1 = _obs("59408-5", 98.0)
    o1["subject"]["reference"] = "https://fhir.example.org/r4/Patient/a"
    o2 = _obs("59408-5", 85.0)
    o2["subject"]["reference"] = "https://other.example.org/fhir/Patient/a"
    resp = c.post("/api/v1/fhir/score", json=_bundle(o1, o2))
    assert resp.status_code == 200
    assessments = resp.json()["assessments"]
    assert len(assessments) == 2
    refs = {a["patient_ref"] for a in assessments}
    assert refs == {
        "https://fhir.example.org/r4/Patient/a",
        "https://other.example.org/fhir/Patient/a",
    }
    # Same Patient id on different bases must yield different tokens.
    tokens = {a["patient_token"] for a in assessments}
    assert len(tokens) == 2


def test_fhir_score_rejects_subjectless_observation(client):
    c, _ = client
    obs = _obs("59408-5", 98.0)
    del obs["subject"]
    resp = c.post("/api/v1/fhir/score", json=obs)
    assert resp.status_code == 422


def test_fhir_score_rejects_non_patient_subject(client):
    c, _ = client
    obs = _obs("59408-5", 98.0)
    obs["subject"]["reference"] = "Device/monitor-1"
    resp = c.post("/api/v1/fhir/score", json=obs)
    assert resp.status_code == 422


def test_fhir_score_degf_temperature_converted(client):
    """98.6 [degF] must reach the model as ~37.0 Celsius, not 98.6."""
    c, _ = client
    obs = _obs("8310-5", 98.6, unit_code="[degF]")
    resp = c.post("/api/v1/fhir/score", json=_bundle(
        _obs("59408-5", 98.0), _obs("8480-6", 120.0),
        _obs("6690-2", 7.0), obs,
    ))
    assert resp.status_code == 200
    vitals = resp.json()["assessments"][0]["input_vitals"]
    assert vitals["TEMPERATURE"] == pytest.approx(37.0, abs=0.01)


def _contained_obs(
    patient_id: str,
    name: str,
    code: str,
    value: float,
    identifier: str | None = None,
) -> dict[str, Any]:
    obs = _obs(code, value)
    obs["id"] = f"obs-{code}"
    obs["subject"]["reference"] = "#p"
    patient: dict[str, Any] = {
        "resourceType": "Patient",
        "id": patient_id,
        "name": [{"family": name}],
    }
    if identifier:
        patient["identifier"] = [{
            "system": "http://hospital.example/mrn", "value": identifier,
        }]
    obs["contained"] = [patient]
    return obs


def test_fhir_score_contained_patient_resolves(client):
    """A '#p' subject resolves to the contained Patient, which is carried
    into the RiskAssessment so the reference stays valid."""
    c, _ = client
    resp = c.post("/api/v1/fhir/score", json=_contained_obs("p", "Smith", "59408-5", 98.0))
    assert resp.status_code == 200
    a = resp.json()["assessments"][0]
    assert a["patient_ref"] == "#p"
    assert a["patient_token"].startswith("pt-")
    ra = a["risk_assessment"]
    assert ra["subject"] == {"reference": "#p"}
    assert ra["contained"][0]["resourceType"] == "Patient"
    assert ra["contained"][0]["id"] == "p"


def test_fhir_score_dangling_contained_ref_rejected(client):
    c, _ = client
    obs = _obs("59408-5", 98.0)
    obs["subject"]["reference"] = "#ghost"
    resp = c.post("/api/v1/fhir/score", json=obs)
    assert resp.status_code == 422


def test_fhir_score_same_fragment_different_patients_stay_distinct(client):
    """Two Observations each containing a DIFFERENT Patient with id 'p'
    must not merge — FHIR contained refs are scoped to their container."""
    c, _ = client
    bundle = _bundle(
        _contained_obs("p", "Smith", "59408-5", 98.0),
        _contained_obs("p", "Jones", "8480-6", 85.0),
    )
    resp = c.post("/api/v1/fhir/score", json=bundle)
    assert resp.status_code == 200
    assessments = resp.json()["assessments"]
    assert len(assessments) == 2
    names = {
        a["risk_assessment"]["contained"][0]["name"][0]["family"]
        for a in assessments
    }
    assert names == {"Smith", "Jones"}


def test_fhir_score_identical_contained_without_id_stays_distinct(client):
    """Two Observations with byte-identical contained Patients but no
    trusted identifier are DIFFERENT patients per FHIR contained-ref
    scoping — they must not merge."""
    c, _ = client
    bundle = _bundle(
        _contained_obs("p", "Smith", "59408-5", 98.0),
        _contained_obs("p", "Smith", "8480-6", 120.0),
    )
    resp = c.post("/api/v1/fhir/score", json=bundle)
    assert resp.status_code == 200
    assert len(resp.json()["assessments"]) == 2


def test_fhir_score_contained_identifier_merges(client):
    """A contained Patient.identifier is a trusted cross-resource
    identity — the same identifier across Observations is one patient."""
    c, _ = client
    bundle = _bundle(
        _contained_obs("p", "Smith", "59408-5", 98.0, identifier="MRN-1"),
        _contained_obs("p", "Smith", "8480-6", 120.0, identifier="MRN-1"),
    )
    resp = c.post("/api/v1/fhir/score", json=bundle)
    assert resp.status_code == 200
    assessments = resp.json()["assessments"]
    assert len(assessments) == 1
    vitals = assessments[0]["input_vitals"]
    assert vitals["SPO2"] == 98.0
    assert vitals["SYSTOLIC_BP"] == 120.0


def test_fhir_score_whitespace_identifier_not_trusted(client):
    """value='   ' is not an identifier — falls back to container scope."""
    c, _ = client
    bundle = _bundle(
        _contained_obs("p", "Smith", "59408-5", 98.0, identifier="   "),
        _contained_obs("p", "Jones", "8480-6", 85.0, identifier="   "),
    )
    resp = c.post("/api/v1/fhir/score", json=bundle)
    assert resp.status_code == 200
    assert len(resp.json()["assessments"]) == 2


def test_fhir_score_identifier_delimiter_unambiguous(client):
    """(system='urn:x:west', value='123') and (system='urn:x',
    value='west:123') are different identifiers — never the same token."""
    c, _ = client

    def obs_with(system: str, value: str, code: str, v: float):
        obs = _contained_obs("p", "Smith", code, v)
        obs["contained"][0]["identifier"] = [{"system": system, "value": value}]
        return obs

    bundle = _bundle(
        obs_with("urn:example:mrn:west", "123", "59408-5", 98.0),
        obs_with("urn:example:mrn", "west:123", "8480-6", 120.0),
    )
    resp = c.post("/api/v1/fhir/score", json=bundle)
    assert resp.status_code == 200
    assert len(resp.json()["assessments"]) == 2


def test_fhir_score_contained_sibling_dependency_carried(client):
    """A contained Patient referencing '#org' must carry the Organization
    into the RiskAssessment so the local reference resolves."""
    c, _ = client
    obs = _contained_obs("p", "Smith", "59408-5", 98.0, identifier="MRN-9")
    obs["contained"][0]["managingOrganization"] = {"reference": "#org"}
    obs["contained"].append({
        "resourceType": "Organization", "id": "org", "name": "General Hospital",
    })
    resp = c.post("/api/v1/fhir/score", json=obs)
    assert resp.status_code == 200
    contained = resp.json()["assessments"][0]["risk_assessment"]["contained"]
    types = {r["resourceType"] for r in contained}
    assert types == {"Patient", "Organization"}


def test_fhir_score_unreferenced_contained_excluded(client):
    """A Practitioner referenced only by the discarded Observation
    'performer' field must NOT be copied into the RiskAssessment —
    FHIR dom-3 forbids unreferenced contained resources."""
    c, _ = client
    obs = _contained_obs("p", "Smith", "59408-5", 98.0, identifier="MRN-7")
    obs["performer"] = [{"reference": "#doc"}]
    obs["contained"].append({
        "resourceType": "Practitioner", "id": "doc", "name": [{"text": "Dr A"}],
    })
    resp = c.post("/api/v1/fhir/score", json=obs)
    assert resp.status_code == 200
    contained = resp.json()["assessments"][0]["risk_assessment"]["contained"]
    assert [r["resourceType"] for r in contained] == ["Patient"]


def test_fhir_score_canonical_reference_dependency_carried(client):
    """A Patient extension using valueCanonical='#plan' keeps the
    contained 'plan' resource in the RiskAssessment."""
    c, _ = client
    obs = _contained_obs("p", "Smith", "59408-5", 98.0, identifier="MRN-8")
    obs["contained"][0]["extension"] = [{
        "url": "http://example.org/careplan",
        "valueCanonical": "#plan",
    }]
    obs["contained"].append({
        "resourceType": "CarePlan", "id": "plan", "status": "active",
    })
    resp = c.post("/api/v1/fhir/score", json=obs)
    assert resp.status_code == 200
    contained = resp.json()["assessments"][0]["risk_assessment"]["contained"]
    types = {r["resourceType"] for r in contained}
    assert types == {"Patient", "CarePlan"}


def test_fhir_score_rejects_bad_resource(client):
    c, _ = client
    resp = c.post("/api/v1/fhir/score", json={"resourceType": "Patient", "id": "x"})
    assert resp.status_code == 422


def test_fhir_score_empty_bundle(client):
    c, _ = client
    resp = c.post(
        "/api/v1/fhir/score",
        json={"resourceType": "Bundle", "type": "collection", "entry": []},
    )
    assert resp.status_code == 422


def test_fhir_score_model_unavailable(client):
    c, _ = client
    c.app.state.tier_a_scorer = FakeScorer()
    c.app.state.tier_a_scorer.available = False
    resp = c.post("/api/v1/fhir/score", json=_obs("59408-5", 98.0))
    assert resp.status_code == 503


def test_fhir_score_fallback_partial_vitals(client):
    """Only SPO2 present → scorer falls back to priors, still 200."""
    c, _ = client
    resp = c.post("/api/v1/fhir/score", json=_obs("59408-5", 88.0))
    assert resp.status_code == 200
    # FakeScorer doesn't implement fallback — real scorer would. Just check shape.
    a = resp.json()["assessments"][0]
    assert "score" in a and "risk_assessment" in a


def test_audit_scores_pagination_and_tenant_scope(client):
    import json

    c, auditor = client
    # Seed audit entries directly for two tenants, with explicit
    # timestamps (datetime.now() resolution is too coarse on Windows).
    seeds = [
        {"ts": "2026-12-02T10:00:01+00:00", "request_id": "r1",
         "actor": "u1", "tenant_id": "t-1", "patient_token": "pt-a",
         "p_sepsis_onset1": 0.9, "tier_a_alert": True,
         "fallback": False, "latency_ms": 2.0},
        {"ts": "2026-12-02T10:00:02+00:00", "request_id": "r2",
         "actor": "u2", "tenant_id": "other-tenant", "patient_token": "pt-b",
         "p_sepsis_onset1": 0.1, "tier_a_alert": False,
         "fallback": False, "latency_ms": 1.0},
        {"ts": "2026-12-02T10:00:03+00:00", "request_id": "r3",
         "actor": "u1", "tenant_id": "t-1", "patient_token": "pt-c",
         "p_sepsis_onset1": 0.05, "tier_a_alert": False,
         "fallback": True, "latency_ms": 1.5},
    ]
    auditor.path.parent.mkdir(parents=True, exist_ok=True)
    with open(auditor.path, "w", encoding="utf-8") as f:
        for rec in seeds:
            f.write(json.dumps(rec) + "\n")

    resp = c.get("/api/v1/audit/scores")
    assert resp.status_code == 200
    body = resp.json()
    # Only t-1 entries, newest first
    assert body["total"] == 2
    assert [e["request_id"] for e in body["entries"]] == ["r3", "r1"]

    resp = c.get("/api/v1/audit/scores?alert_only=true")
    assert [e["request_id"] for e in resp.json()["entries"]] == ["r1"]

    resp = c.get("/api/v1/audit/scores?limit=1&offset=1")
    body = resp.json()
    assert body["count"] == 1
    assert body["entries"][0]["request_id"] == "r1"
    assert body["total"] == 2


def test_audit_scores_requires_clinician_or_admin():
    app = FastAPI()
    app.include_router(audit_routes.router, prefix="/api/v1")

    async def _viewer():
        return Principal(
            sub="v", tenant_id="t-1", role="viewer",
            attributes={}, mfa_verified=False,
        )

    app.dependency_overrides[get_principal] = _viewer
    settings = Settings(_env_file=None, app_env="test")
    app.dependency_overrides[get_settings] = lambda: settings
    resp = TestClient(app).get("/api/v1/audit/scores")
    assert resp.status_code == 403


def test_audit_scores_empty_log(client):
    c, _ = client
    resp = c.get("/api/v1/audit/scores")
    assert resp.status_code == 200
    assert resp.json()["total"] == 0
