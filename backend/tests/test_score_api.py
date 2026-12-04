"""API tests for POST /api/v1/score — Tier-A sepsis hot path.

Endpoint logic is tested against an injected fake scorer so CI needs no
ONNX runtime; the real TierAScorer is covered separately in
test_tier_a_scorer.py (skipped when the artifact is absent).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import score as score_routes
from app.api.score import get_auditor
from app.auth.oidc import Principal, get_principal
from app.services.score_audit import ScoreAuditor


class FakeScorer:
    """Deterministic stand-in for TierAScorer."""

    def __init__(self, available: bool = True):
        self.available = available
        self.last_vitals: dict[str, Any] | None = None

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
        p1 = 0.91 if sepsis else 0.04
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
            "explainability": {
                "baseline_p1": 0.026,
                "features": [
                    {"feature": "SPO2", "value": spo2, "reference": 95.9,
                     "delta_p_sepsis": 0.5 if spo2 < 92 else 0.0,
                     "direction": "increases_risk" if spo2 < 92 else "neutral"},
                ],
            },
            "fallback": is_fallback,
            "fallback_reason": "missing or invalid vital" if is_fallback else None,
        }


@pytest.fixture
def client(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(score_routes.router, prefix="/api/v1")

    principal = Principal(
        sub="tester", tenant_id="t-1", role="clinician",
        attributes={}, mfa_verified=False,
    )
    app.dependency_overrides[get_principal] = lambda: principal
    auditor = ScoreAuditor(tmp_path / "audit.jsonl")
    app.dependency_overrides[get_auditor] = lambda: auditor
    app.state.tier_a_scorer = FakeScorer()
    app.state.audit_path = tmp_path / "audit.jsonl"
    return TestClient(app), auditor


def _post(client: TestClient, payload: dict[str, Any]):
    return client.post("/api/v1/score", json=payload)


def test_health_of_score_endpoint_normal(client):
    c, _ = client
    resp = _post(c, {
        "SPO2": 99, "SYSTOLIC_BP": 125, "TEMPERATURE": 36.8, "WBC": 7.0,
        "patient_token": "pt-1",
    })
    assert resp.status_code == 200
    body = resp.json()
    for key in ("P_SEPSIS_ONSET0", "P_SEPSIS_ONSET1", "EM_EVENTPROBABILITY",
                "EM_PROBABILITY", "I_SEPSIS_ONSET", "EM_CLASSIFICATION",
                "TIER_A_ALERT", "explainability", "request_id"):
        assert key in body
    assert body["P_SEPSIS_ONSET1"] == pytest.approx(0.04)
    assert body["TIER_A_ALERT"] is False
    assert body["fallback"] is False


def test_score_high_risk(client):
    c, _ = client
    resp = _post(c, {
        "spo2": 88, "systolic_bp": 85, "temperature": 39.2, "wbc": 18.0,
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["P_SEPSIS_ONSET1"] == pytest.approx(0.91)
    assert body["TIER_A_ALERT"] is True
    assert body["I_SEPSIS_ONSET"] == "1"


def test_score_missing_vitals_falls_back(client):
    c, _ = client
    resp = _post(c, {"SPO2": 98, "TEMPERATURE": 37.0})
    assert resp.status_code == 200
    body = resp.json()
    assert body["fallback"] is True
    assert body["fallback_reason"]


def test_score_model_unavailable(client):
    c, _ = client
    c.app.state.tier_a_scorer = FakeScorer(available=False)
    resp = _post(c, {"SPO2": 98, "SYSTOLIC_BP": 120,
                     "TEMPERATURE": 37.0, "WBC": 8.0})
    assert resp.status_code == 503


def test_score_audit_logged(client, tmp_path):
    c, auditor = client
    _post(c, {"SPO2": 88, "SYSTOLIC_BP": 85,
              "TEMPERATURE": 39.2, "WBC": 18.0})
    records = auditor.read_all()
    assert len(records) == 1
    rec = records[0]
    assert rec["actor"] == "tester"
    assert rec["input_vitals"]["SPO2"] == 88
    assert rec["p_sepsis_onset1"] == pytest.approx(0.91)
    assert rec["tier_a_alert"] is True
    assert rec["ts"]


def test_score_rejects_non_object_body(client):
    c, _ = client
    resp = c.post("/api/v1/score", json=[1, 2, 3])
    assert resp.status_code == 400


def test_score_rejects_oversized_body(client):
    """A score request is a handful of vitals — bodies over the shared
    5 MiB cap are rejected before JSON parsing."""
    c, _ = client
    resp = c.post(
        "/api/v1/score",
        content=b'{"pad":"' + b"x" * (6 * 1024 * 1024) + b'"}',
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413


def test_real_scorer_artifact_if_present(tmp_path):
    """Exercise the real ONNX path when models/sepsis_tier_a.onnx exists
    (local dev / after export_onnx.py). Skipped in CI."""
    from app.sas.tier_a import TierAScorer

    model = Path(__file__).resolve().parents[2] / "models" / "sepsis_tier_a.onnx"
    if not model.exists():
        pytest.skip("sepsis_tier_a.onnx not present")
    scorer = TierAScorer(model)
    result = scorer.score({
        "SPO2": 88, "SYSTOLIC_BP": 85, "TEMPERATURE": 39.2, "WBC": 18.0,
    })
    assert result["P_SEPSIS_ONSET1"] > 0.5
    assert result["TIER_A_ALERT"] is True
    feats = result["explainability"]["features"]
    assert len(feats) == 4
    assert all("direction" in f and "delta_p_sepsis" in f for f in feats)


def test_non_finite_vital_falls_back_and_audit_is_valid_json(client, tmp_path):
    """1e999 parses to inf — scorer falls back AND the audit line stays
    strict-valid JSON (non-finite floats become null)."""
    c, auditor = client
    resp = c.post(
        "/api/v1/score",
        content=b'{"SPO2": 1e999, "SYSTOLIC_BP": 120, "TEMPERATURE": 37.0, "WBC": 8.0}',
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["fallback"] is True

    raw = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    # Strict JSON: reject Infinity/NaN tokens.
    rec = json.loads(raw, parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
    assert rec["input_vitals"]["SPO2"] is None


def test_fallback_result_shape_complete():
    """Fallback responses still carry model identity + explainability."""
    from app.sas.tier_a import TierAScorer

    scorer = TierAScorer(model_path="/nonexistent/model.onnx")
    result = scorer.score({"SPO2": 98})  # missing 3 vitals → fallback
    assert result["fallback"] is True
    assert result["model_id"]
    assert result["model_version"]
    assert "explainability" in result
    assert result["TIER_A_ALERT"] is False


def test_real_scorer_oversized_int_falls_back():
    """JSON ints beyond float range raise OverflowError on float() —
    must be treated as invalid input, not a 500."""
    from app.sas.tier_a import TierAScorer

    scorer = TierAScorer(model_path="/nonexistent/model.onnx")
    result = scorer.score({
        "SPO2": 10**400, "SYSTOLIC_BP": 120,
        "TEMPERATURE": 37.0, "WBC": 8.0,
    })
    assert result["fallback"] is True
    assert "SPO2" in result["fallback_reason"]
