"""Tier-A sepsis scorer — ONNX runtime emitting the SAS Model Manager
export contract plus per-feature attribution.

Output schema mirrors dmcas_scoreoutputs.json / dmcas_epscorecode.sas:
    P_SEPSIS_ONSET0, P_SEPSIS_ONSET1, EM_EVENTPROBABILITY,
    EM_PROBABILITY, I_SEPSIS_ONSET, EM_CLASSIFICATION
plus TIER_A_ALERT and an explainability block.

Fallback priors from the export: when any required vital is missing,
NaN, or non-finite the scorer returns the class priors
(0.974 / 0.026) rather than scoring garbage — matching SAS behavior
for incomplete records.

Feature attribution is model-agnostic: each vital is perturbed back to
its training reference (median) value one at a time and the delta in
P_SEPSIS_ONSET1 is reported as that feature's directional contribution.
"""

from __future__ import annotations

import math
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

# SAS export contract — dmcas_scoreinputs.json, exact order.
FEATURE_ORDER = ["SPO2", "SYSTOLIC_BP", "TEMPERATURE", "WBC"]

# Training-set medians from models/sepsis_features.csv — the reference
# point each vital is perturbed back to for attribution.
FEATURE_REFERENCE = {
    "SPO2": 95.9369,
    "SYSTOLIC_BP": 115.3802,
    "TEMPERATURE": 37.2081,
    "WBC": 10.5683,
}

# Fallback priors from the SAS export.
P0_FALLBACK = 0.974
P1_FALLBACK = 0.026

_MODEL_ID = "sepsis-tier-a-onnx"
_MODEL_VERSION = "1.0.0-local"
_NEUTRAL_EPS = 1e-4


class ModelUnavailableError(RuntimeError):
    """Raised when the ONNX artifact is absent or fails to load."""


class TierAScorer:
    """Sub-50ms ONNX inference for the sepsis champion (Tier A hot path)."""

    def __init__(
        self,
        model_path: str | Path,
        alert_threshold: float = 0.5,
        expected_sha256: str | None = None,
    ) -> None:
        self.model_path = Path(model_path)
        self.alert_threshold = alert_threshold
        self._session = None
        self._session_lock = threading.Lock()
        self._expected_sha256 = (expected_sha256 or "").strip().lower()
        # Version comes from the artifact sidecar. Resolved eagerly so
        # the incomplete-vitals fallback path — which never loads the
        # session — reports the same provenance as scored requests.
        from app.sas.model_artifact import artifact_version

        self._model_version = artifact_version(self.model_path, _MODEL_VERSION)

    @property
    def available(self) -> bool:
        return self.model_path.exists()

    def _load(self):
        if self._session is not None:
            return self._session
        # Lazy session init is coordinated — concurrent first requests
        # must not race ort.InferenceSession construction.
        with self._session_lock:
            if self._session is not None:
                return self._session
            if not self.available:
                raise ModelUnavailableError(
                    f"ONNX model not found: {self.model_path}"
                )
            from app.sas.model_artifact import (
                read_verified_artifact,
                validate_model_inputs,
            )

            # Read once: pinned digests are verified over these exact
            # bytes and the same bytes go to the runtime (no TOCTOU
            # window between check and load).
            if self._expected_sha256:
                data = read_verified_artifact(
                    self.model_path, self._expected_sha256
                )
            else:
                data = self.model_path.read_bytes()
            import onnxruntime as ort

            session = ort.InferenceSession(data, providers=["CPUExecutionProvider"])
            validate_model_inputs(
                session, expected_width=len(FEATURE_ORDER), task="sepsis-tier-a"
            )
            self._session = session
            return self._session

    # -- internals ------------------------------------------------------

    @staticmethod
    def _coerce(vitals: dict[str, Any]) -> tuple[dict[str, float] | None, str | None]:
        """Return {FEATURE: float} or (None, reason)."""
        out: dict[str, float] = {}
        for name in FEATURE_ORDER:
            v = vitals.get(name)
            if v is None:
                return None, f"missing {name}"
            try:
                f = float(v)
            except (TypeError, ValueError, OverflowError):
                # OverflowError: JSON ints beyond float range (e.g. 10**400)
                return None, f"non-numeric {name}={v!r}"
            if not math.isfinite(f):
                return None, f"non-finite {name}={v!r}"
            out[name] = f
        return out, None

    def _p1(self, session, row: list[float]) -> float:
        """P(SEPSIS_ONSET=1) for one feature row in FEATURE_ORDER."""
        x = np.array([row], dtype=np.float32)
        outputs = session.run(None, {session.get_inputs()[0].name: x})
        for out in outputs:
            arr = np.asarray(out)
            if arr.ndim == 2 and arr.shape[1] == 2:
                return float(arr[0, 1])
        if len(outputs) == 1:
            arr = np.asarray(outputs[0])
            if arr.size == 1:
                return float(arr.reshape(-1)[0])
        raise RuntimeError(
            f"ONNX outputs have no usable probability tensor: "
            f"{[np.asarray(o).shape for o in outputs]}"
        )

    @staticmethod
    def _result(p0: float, p1: float, threshold: float) -> dict[str, Any]:
        predicted = "1" if p1 >= 0.5 else "0"
        return {
            "P_SEPSIS_ONSET0": p0,
            "P_SEPSIS_ONSET1": p1,
            "EM_EVENTPROBABILITY": p1,
            "EM_PROBABILITY": max(p0, p1),
            "I_SEPSIS_ONSET": predicted,
            "EM_CLASSIFICATION": predicted,
            "TIER_A_ALERT": p1 >= threshold,
            "alert_threshold": threshold,
        }

    def _fallback(self, reason: str) -> dict[str, Any]:
        result = self._result(P0_FALLBACK, P1_FALLBACK, self.alert_threshold)
        result.update({
            "model_id": _MODEL_ID,
            "model_version": self._model_version,
            "explainability": {
                "baseline_p1": P1_FALLBACK,
                "features": [],
                "note": "attribution unavailable for incomplete vitals",
            },
            "fallback": True,
            "fallback_reason": reason,
        })
        return result

    # -- public API -----------------------------------------------------

    def score(self, vitals: dict[str, Any]) -> dict[str, Any]:
        """Score one patient. `vitals` uses the SAS column names."""
        coerced, reason = self._coerce(vitals)
        start = time.perf_counter()
        if reason is not None:
            result = self._fallback(reason)
            result["latency_ms"] = round((time.perf_counter() - start) * 1000, 3)
            return result

        session = self._load()  # raises ModelUnavailableError if absent
        row = [coerced[k] for k in FEATURE_ORDER]
        p1 = self._p1(session, row)
        p0 = 1.0 - p1
        result = self._result(p0, p1, self.alert_threshold)

        result["explainability"] = self._explain(session, coerced, p1)
        result["model_id"] = _MODEL_ID
        result["model_version"] = self._model_version
        result["latency_ms"] = round((time.perf_counter() - start) * 1000, 3)
        result["fallback"] = False
        return result

    def _explain(
        self, session, vitals: dict[str, float], p1: float
    ) -> dict[str, Any]:
        """Per-feature directional contribution via one-at-a-time
        perturbation to the training reference value."""
        baseline_row = [FEATURE_REFERENCE[k] for k in FEATURE_ORDER]
        baseline_p1 = self._p1(session, baseline_row)

        contributions = []
        for name in FEATURE_ORDER:
            perturbed = dict(vitals)
            perturbed[name] = FEATURE_REFERENCE[name]
            p1_perturbed = self._p1(
                session, [perturbed[k] for k in FEATURE_ORDER]
            )
            delta = p1 - p1_perturbed
            if delta > _NEUTRAL_EPS:
                direction = "increases_risk"
            elif delta < -_NEUTRAL_EPS:
                direction = "decreases_risk"
            else:
                direction = "neutral"
            contributions.append({
                "feature": name,
                "value": vitals[name],
                "reference": FEATURE_REFERENCE[name],
                "delta_p_sepsis": round(delta, 6),
                "direction": direction,
            })
        contributions.sort(key=lambda c: abs(c["delta_p_sepsis"]), reverse=True)
        return {"baseline_p1": round(baseline_p1, 6), "features": contributions}
