"""Drift monitoring tests — PSI/z-shift computation and the
/api/v1/drift/sepsis endpoint."""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import drift as drift_routes
from app.auth.oidc import Principal, get_principal
from app.config import Settings, get_settings as _get_settings
from app.services import drift as drift_mod
from app.services.score_audit import ScoreAuditor


def _baseline() -> dict:
    return {
        "generated_at": "2026-01-01T00:00:00+00:00",
        "source_csv": "sepsis_features.csv",
        "onnx_model": "sepsis_tier_a.onnx",
        "n_samples": 1000,
        "alert_threshold": 0.5,
        "features": {
            "SPO2": {
                "mean": 96.0, "std": 3.0, "min": 85.0, "max": 100.0,
                "decile_edges": [92.0, 94.0, 95.0, 96.0, 97.0, 98.0, 99.0],
                "decile_probs": [0.125] * 8,
            },
            "SYSTOLIC_BP": {
                "mean": 120.0, "std": 20.0,
                "decile_edges": [90.0, 100.0, 110.0, 120.0, 130.0, 140.0, 150.0],
                "decile_probs": [0.125] * 8,
            },
            "TEMPERATURE": {
                "mean": 37.0, "std": 0.8,
                "decile_edges": [36.0, 36.5, 37.0, 37.5, 38.0, 38.5, 39.0],
                "decile_probs": [0.125] * 8,
            },
            "WBC": {
                "mean": 10.0, "std": 4.0,
                "decile_edges": [5.0, 7.0, 9.0, 11.0, 13.0, 15.0, 17.0],
                "decile_probs": [0.125] * 8,
            },
        },
        "p_sepsis_onset1": {
            "mean": 0.1, "std": 0.15, "alert_rate": 0.05,
            "decile_edges": [0.02, 0.05, 0.08, 0.12, 0.2, 0.4, 0.7],
            "decile_probs": [0.125] * 8,
        },
    }


def _entries(n: int, vitals: dict, p1: float = 0.1,
             alert: bool = False, tenant: str = "t-1") -> list[dict]:
    return [
        {
            "ts": f"2026-02-01T00:{i % 60:02d}:00+00:00",
            "tenant_id": tenant,
            "input_vitals": dict(vitals),
            "p_sepsis_onset1": p1,
            "tier_a_alert": alert,
        }
        for i in range(n)
    ]


def _spread_entries(n: int, tenant: str = "t-1") -> list[dict]:
    """Entries whose vitals/p1 sit at baseline decile midpoints — a
    realistic stable distribution (a point mass would itself be PSI
    drift)."""
    spo2s = [90, 93, 94.5, 95.5, 96.5, 97.5, 98.5, 100, 91, 99]
    sbps = [80, 95, 105, 115, 125, 135, 145, 160, 85, 150]
    temps = [35.5, 36.25, 36.75, 37.25, 37.75, 38.25, 38.75, 39.5, 36.0, 38.0]
    wbcs = [4, 6, 8, 10, 12, 14, 16, 18, 5, 15]
    p1s = [0.01, 0.035, 0.065, 0.1, 0.16, 0.3, 0.45, 0.55, 0.02, 0.09]
    return [
        {
            "ts": f"2026-02-01T00:{i % 60:02d}:00+00:00",
            "tenant_id": tenant,
            "input_vitals": {
                "SPO2": spo2s[i % 10],
                "SYSTOLIC_BP": sbps[i % 10],
                "TEMPERATURE": temps[i % 10],
                "WBC": wbcs[i % 10],
            },
            "p_sepsis_onset1": p1s[i % 10],
            "tier_a_alert": p1s[i % 10] >= 0.5,
        }
        for i in range(n)
    ]


def test_compute_drift_stable():
    report = drift_mod.compute_drift(_spread_entries(50), _baseline())
    assert report["status"] in {"stable", "moderate"}
    assert report["samples"] == 50
    assert set(report["features"]) == {"SPO2", "SYSTOLIC_BP",
                                     "TEMPERATURE", "WBC"}
    assert report["risk"]["n"] == 50


def test_compute_drift_detects_feature_shift():
    # SPO2 collapsed to ~80 — far below every baseline decile edge.
    vitals = {"SPO2": 80.0, "SYSTOLIC_BP": 120.0,
              "TEMPERATURE": 37.0, "WBC": 10.0}
    report = drift_mod.compute_drift(
        _entries(50, vitals, p1=0.1), _baseline()
    )
    assert report["features"]["SPO2"]["status"] == "drift"
    assert report["status"] == "drift"


def test_compute_drift_detects_alert_rate_shift():
    vitals = {"SPO2": 96.0, "SYSTOLIC_BP": 120.0,
              "TEMPERATURE": 37.0, "WBC": 10.0}
    # Baseline alert rate 0.05 → observed 1.0 is a massive shift.
    report = drift_mod.compute_drift(
        _entries(50, vitals, p1=0.9, alert=True), _baseline()
    )
    assert report["risk"]["status"] == "drift"
    assert report["risk"]["alert_rate_delta"] == pytest.approx(0.95, abs=0.01)


def test_compute_drift_insufficient_data():
    report = drift_mod.compute_drift(_entries(5, {}), _baseline())
    assert report["status"] == "insufficient_data"
    assert report["samples"] == 5


def test_psi_known_values():
    # Identical distributions → PSI ≈ 0.
    edges = [1.0, 2.0, 3.0]
    probs = [0.25, 0.25, 0.25, 0.25]
    actual = [0.5, 1.5, 2.5, 3.5] * 25
    psi = drift_mod._psi(edges, probs, actual)
    assert psi == pytest.approx(0.0, abs=1e-6)
    # Actual mass concentrated in one bin → large PSI.
    psi2 = drift_mod._psi(edges, probs, [0.5] * 100)
    assert psi2 > 1.0


# ── endpoint ────────────────────────────────────────────────────────────

@pytest.fixture
def drift_client(tmp_path):
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(_baseline()))
    app = FastAPI()
    app.include_router(drift_routes.router, prefix="/api/v1")

    principal = Principal(
        sub="tester", tenant_id="t-1", role="clinician",
        attributes={}, mfa_verified=False,
    )
    app.dependency_overrides[get_principal] = lambda: principal
    settings = Settings(
        _env_file=None,
        app_env="test",
        score_audit_backend="jsonl",
        score_audit_log_path=str(tmp_path / "audit.jsonl"),
        drift_baseline_path=str(baseline_path),
        drift_min_samples=10,
    )
    app.dependency_overrides[_get_settings] = lambda: settings
    auditor = ScoreAuditor(tmp_path / "audit.jsonl")
    for e in _entries(40, {"SPO2": 96.0, "SYSTOLIC_BP": 120.0,
                           "TEMPERATURE": 37.0, "WBC": 10.0}):
        auditor._append(json.dumps(e) + "\n")
    # Other tenant's entries must be excluded.
    for e in _entries(40, {"SPO2": 80.0}, tenant="t-2"):
        auditor._append(json.dumps(e) + "\n")
    return TestClient(app)


def test_drift_endpoint_returns_report(drift_client):
    resp = drift_client.get("/api/v1/drift/sepsis?window=100")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] in {"stable", "moderate", "drift"}
    assert body["samples"] == 40  # tenant-scoped, t-2 excluded
    assert body["window"] == 100
    assert "SPO2" in body["features"]


def test_drift_endpoint_window_limits(drift_client):
    assert drift_client.get("/api/v1/drift/sepsis?window=1").status_code == 422
    assert drift_client.get("/api/v1/drift/sepsis?window=99999").status_code == 422


def test_drift_endpoint_missing_baseline(tmp_path):
    app = FastAPI()
    app.include_router(drift_routes.router, prefix="/api/v1")
    principal = Principal(
        sub="t", tenant_id="t-1", role="admin", attributes={}, mfa_verified=False,
    )
    app.dependency_overrides[get_principal] = lambda: principal
    settings = Settings(
        _env_file=None, app_env="test",
        score_audit_log_path=str(tmp_path / "none.jsonl"),
        drift_baseline_path=str(tmp_path / "missing.json"),
    )
    app.dependency_overrides[_get_settings] = lambda: settings
    resp = TestClient(app).get("/api/v1/drift/sepsis")
    assert resp.status_code == 503
