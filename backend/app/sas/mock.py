"""Deterministic mock adapter — local dev and CI.

Produces stable, explainable scores from a small vitals feature vector so
the entire pipeline (ingest → queue → score → audit → SSE) is exercisable
without any SAS infrastructure.
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

from app.sas.base import ScoreResult, risk_band

_FEATURE_WEIGHTS = {
    "heart_rate": 0.22,
    "respiratory_rate": 0.20,
    "systolic_bp": 0.18,    # contribution inverts value: lower BP → higher contrib
    "temperature": 0.15,
    "spo2": 0.15,           # contribution inverts value: lower SpO2 → higher contrib
    "wbc": 0.10,
}


def _features(row: dict[str, Any]) -> dict[str, float]:
    feats = row.get("features", {})
    return {k: float(feats.get(k, 0.0) or 0.0) for k in _FEATURE_WEIGHTS}


def _score_one(row: dict[str, Any]) -> tuple[float, list[dict[str, Any]]]:
    feats = _features(row)
    # Normalize each feature to a 0..1 contribution.
    contribs: dict[str, float] = {
        "heart_rate": min(max((feats["heart_rate"] - 60) / 60, 0.0), 1.0),
        "respiratory_rate": min(max((feats["respiratory_rate"] - 12) / 20, 0.0), 1.0),
        "systolic_bp": min(max((100 - feats["systolic_bp"]) / 60, 0.0), 1.0),
        "temperature": min(max((feats["temperature"] - 36.5) / 3.0, 0.0), 1.0),
        "spo2": min(max((98 - feats["spo2"]) / 10, 0.0), 1.0),
        "wbc": min(max(abs(feats["wbc"] - 7.0) / 10.0, 0.0), 1.0),
    }
    raw = sum(_FEATURE_WEIGHTS[k] * contribs[k] for k in _FEATURE_WEIGHTS)
    score = round(1.0 / (1.0 + pow(2.718281828, -8.0 * (raw - 0.35))), 4)

    reason_codes = [
        {
            "code": f"FEAT_{k.upper()}",
            "feature": k,
            "contribution": round(contribs[k] * abs(_FEATURE_WEIGHTS[k]) * 8.0, 4),
            "direction": "increases_risk" if _FEATURE_WEIGHTS[k] > 0 else "decreases_risk",
        }
        for k in sorted(contribs, key=lambda k: contribs[k], reverse=True)[:3]
        if contribs[k] > 0.05
    ]
    return score, reason_codes


class MockScoringAdapter:
    model_id = "sepsis-mock-v0"

    async def score_batch(
        self, rows: list[dict[str, Any]], task: str = "sepsis_early_warning"
    ) -> list[ScoreResult]:
        out: list[ScoreResult] = []
        for row in rows:
            start = time.perf_counter()
            score, reasons = _score_one(row)
            latency = (time.perf_counter() - start) * 1000
            out.append(
                ScoreResult(
                    model_id=self.model_id,
                    model_version="0.1.0",
                    score=score,
                    risk_band=risk_band(score),
                    reason_codes=reasons,
                    latency_ms=round(latency, 3),
                )
            )
        return out

    async def health(self) -> bool:
        return True


def feature_hash(row: dict[str, Any]) -> str:
    canonical = repr(sorted((row.get("features") or {}).items()))
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]
