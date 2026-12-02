"""Tier-A sepsis scorer — ONNX runtime with SAS Model Manager output contract.

Implements the exact output schema produced by the SAS export
(dmcas_scoreoutputs.json / dmcas_epscorecode.sas):

    P_SEPSIS_ONSET0, P_SEPSIS_ONSET1, EM_EVENTPROBABILITY,
    EM_PROBABILITY, I_SEPSIS_ONSET, EM_CLASSIFICATION, TIER_A_ALERT

Fallback priors (from the export): when any required vital is missing,
NaN, or non-finite, the scorer returns the class priors
P_SEPSIS_ONSET0 = 0.974 / P_SEPSIS_ONSET1 = 0.026 rather than scoring
garbage — matching SAS behavior for incomplete records.

Usage:
    python score_pipeline.py            # runs built-in sample checks
    from score_pipeline import TierASepsisScorer
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np

FEATURES = ["SPO2", "SYSTOLIC_BP", "TEMPERATURE", "WBC"]
MODEL_PATH = Path(__file__).with_name("sepsis_tier_a.onnx")

# Fallback priors from the SAS export (class frequencies in training data).
P0_FALLBACK = 0.974
P1_FALLBACK = 0.026
ALERT_THRESHOLD = 0.5


def _fallback_result(reason: str, threshold: float = ALERT_THRESHOLD) -> dict[str, Any]:
    return {
        "P_SEPSIS_ONSET0": P0_FALLBACK,
        "P_SEPSIS_ONSET1": P1_FALLBACK,
        "EM_EVENTPROBABILITY": P1_FALLBACK,
        "EM_PROBABILITY": P0_FALLBACK,
        "I_SEPSIS_ONSET": "0",
        "EM_CLASSIFICATION": "0",
        "TIER_A_ALERT": False,
        "fallback": True,
        "fallback_reason": reason,
    }


class TierASepsisScorer:
    """Sub-50ms ONNX inference for the sepsis champion (Tier A hot path)."""

    def __init__(self, model_path: str | Path = MODEL_PATH,
                 alert_threshold: float = ALERT_THRESHOLD):
        self.model_path = Path(model_path)
        self.alert_threshold = alert_threshold
        self._session = None

    def _load(self):
        if self._session is not None:
            return self._session
        if not self.model_path.exists():
            raise FileNotFoundError(
                f"ONNX model not found: {self.model_path}. "
                "Run export_onnx.py first."
            )
        import onnxruntime as ort

        self._session = ort.InferenceSession(
            str(self.model_path), providers=["CPUExecutionProvider"]
        )
        return self._session

    @staticmethod
    def _vitals_valid(vitals: dict[str, Any]) -> tuple[bool, str | None]:
        for name in FEATURES:
            v = vitals.get(name)
            if v is None:
                return False, f"missing {name}"
            try:
                f = float(v)
            except (TypeError, ValueError):
                return False, f"non-numeric {name}={v!r}"
            if not math.isfinite(f):
                return False, f"non-finite {name}={v!r}"
        return True, None

    def score(self, vitals: dict[str, Any]) -> dict[str, Any]:
        """Score one patient. `vitals` uses the SAS column names."""
        ok, reason = self._vitals_valid(vitals)
        if not ok:
            return _fallback_result(reason)

        session = self._load()
        x = np.array(
            [[float(vitals[k]) for k in FEATURES]], dtype=np.float32
        )
        # skl2onnx zipmap=False emits [label, probabilities[n,2]] — take
        # whichever output is the 2-D probability matrix.
        outputs = session.run(None, {session.get_inputs()[0].name: x})
        proba = None
        for out in outputs:
            arr = np.asarray(out)
            if arr.ndim == 2 and arr.shape[1] == 2:
                proba = arr[0]
                break
        if proba is None:
            raise RuntimeError(
                f"ONNX outputs have no [n,2] probability tensor: "
                f"{[np.asarray(o).shape for o in outputs]}"
            )

        p0, p1 = float(proba[0]), float(proba[1])
        predicted = "1" if p1 >= self.alert_threshold else "0"
        return {
            "P_SEPSIS_ONSET0": p0,
            "P_SEPSIS_ONSET1": p1,
            "EM_EVENTPROBABILITY": p1,
            "EM_PROBABILITY": max(p0, p1),
            "I_SEPSIS_ONSET": predicted,
            "EM_CLASSIFICATION": predicted,
            "TIER_A_ALERT": p1 >= self.alert_threshold,
            "fallback": False,
        }

    def score_batch(self, vitals_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [self.score(v) for v in vitals_rows]


def _demo() -> None:
    scorer = TierASepsisScorer()
    samples = {
        "normal_vitals": {
            "SPO2": 99.0, "SYSTOLIC_BP": 125.0,
            "TEMPERATURE": 36.8, "WBC": 7.0,
        },
        "high_risk_sepsis": {
            "SPO2": 88.0, "SYSTOLIC_BP": 85.0,
            "TEMPERATURE": 39.2, "WBC": 18.0,
        },
        "missing_vitals": {
            "SPO2": 97.0, "SYSTOLIC_BP": None,
            "TEMPERATURE": 37.0, "WBC": 9.0,
        },
    }
    for name, vitals in samples.items():
        result = scorer.score(vitals)
        print(f"--- {name} ---")
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    _demo()
