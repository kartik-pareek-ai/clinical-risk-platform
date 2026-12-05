"""Tier A — ONNX runtime scoring (sub-50ms hot path).

Model artifacts are exported from SAS Model Manager (ONNX) and mounted
read-only. Viya remains the authoritative model factory; this adapter is
a pure inference runtime. Falls back cleanly when the artifact is absent.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from app.config import Settings
from app.sas.base import ScoreResult, risk_band
from app.sas.model_artifact import (
    artifact_version,
    read_verified_artifact,
    validate_model_inputs,
)


class OnnxScoringAdapter:
    """Loads an ONNX model lazily; optional until artifacts are mounted."""

    def __init__(self, settings: Settings, task: str = "sepsis_early_warning"):
        self.settings = settings
        self.task = task
        self._session = None
        self.model_id = "sepsis-onnx"
        self.model_version = "0.1.0"
        path = settings.onnx_sepsis_model_path if task == "sepsis_early_warning" else settings.onnx_readmission_model_path
        self.model_path = path
        self.available = bool(path and os.path.exists(path))
        # Integrity + provenance are resolved at load; a bad pinned
        # digest or width-mismatched artifact fails closed there.
        self._expected_sha256 = settings.onnx_model_sha256.strip().lower()

    def _load(self):
        if self._session is not None:
            return self._session
        if not self.available:
            raise RuntimeError(f"ONNX model not found at {self.model_path}")
        # Read the artifact once: when a digest is pinned the verified
        # bytes are what get loaded — the path is never reopened, so a
        # swapped file cannot bypass the check (TOCTOU).
        if self._expected_sha256:
            data = read_verified_artifact(self.model_path, self._expected_sha256)
        else:
            data = Path(self.model_path).read_bytes()
        import onnxruntime as ort  # optional dependency — imported lazily

        session = ort.InferenceSession(data, providers=["CPUExecutionProvider"])
        # Contract check: the export must take exactly the feature
        # vector width we score with. A width mismatch is an artifact
        # bug — fail at load, not mid-batch.
        validate_model_inputs(session, expected_width=len(_FEATURE_ORDER), task=self.task)
        self._session = session
        self.model_version = artifact_version(self.model_path, self.model_version)
        return self._session

    async def score_batch(
        self, rows: list[dict[str, Any]], task: str | None = None
    ) -> list[ScoreResult]:
        task = task or self.task
        if task != self.task or not self.available:
            raise RuntimeError("ONNX adapter not configured for this task/artifact")
        session = self._load()
        import numpy as np

        input_name = session.get_inputs()[0].name

        # Rows missing any required vital get the SAS export's fallback
        # priors instead of being scored on zero-filled garbage.
        import math

        def _complete(feats: dict[str, Any]) -> bool:
            for k in _FEATURE_ORDER:
                v = feats.get(k)
                if v is None:
                    return False
                try:
                    if not math.isfinite(float(v)):
                        return False
                except (TypeError, ValueError):
                    return False
            return True

        results: list[ScoreResult | None] = []
        valid_idx: list[int] = []
        for i, r in enumerate(rows):
            feats = r.get("features") or {}
            if _complete(feats):
                valid_idx.append(i)
                results.append(None)
            else:
                results.append(ScoreResult(
                    model_id=self.model_id,
                    model_version=self.model_version,
                    score=_P1_FALLBACK,
                    risk_band=risk_band(_P1_FALLBACK),
                    reason_codes=[{
                        "code": "fallback_missing_vitals",
                        "detail": "incomplete feature vector; SAS fallback priors applied",
                    }],
                ))

        if valid_idx:
            feats = np.array(
                [[float((rows[i].get("features") or {})[k]) for k in _FEATURE_ORDER]
                 for i in valid_idx],
                dtype=np.float32,
            )
            outputs = session.run(None, {input_name: feats})
            scores = None
            for out in outputs:
                arr = np.asarray(out)
                if arr.ndim == 2 and arr.shape[1] == 2:
                    scores = arr[:, 1].reshape(-1).tolist()
                    break
            if scores is None:
                scores = outputs[0].reshape(-1).tolist()
            for i, s in zip(valid_idx, scores):
                results[i] = ScoreResult(
                    model_id=self.model_id,
                    model_version=self.model_version,
                    score=float(s),
                    risk_band=risk_band(float(s)),
                    reason_codes=[],  # Tier A reason codes come from the
                    # SHAP/attribution sidecar — populated in Phase 2.
                )
        return [r for r in results if r is not None]

    async def health(self) -> bool:
        return self.available


# Matches the SAS Model Manager export contract (dmcas_scoreinputs.json):
# ["SPO2", "SYSTOLIC_BP", "TEMPERATURE", "WBC"] mapped to the lowercase
# keys produced by app.fhir.features. Order is significant.
_FEATURE_ORDER = ["spo2", "systolic_bp", "temperature", "wbc"]

# Class-prior fallbacks from the SAS export when vitals are incomplete.
_P0_FALLBACK = 0.974
_P1_FALLBACK = 0.026
