"""Tier A — ONNX runtime scoring (sub-50ms hot path).

Model artifacts are exported from SAS Model Manager (ONNX) and mounted
read-only. Viya remains the authoritative model factory; this adapter is
a pure inference runtime. Falls back cleanly when the artifact is absent.
"""

from __future__ import annotations

import os
from typing import Any

from app.config import Settings
from app.sas.base import ScoreResult, risk_band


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

    def _load(self):
        if self._session is not None:
            return self._session
        if not self.available:
            raise RuntimeError(f"ONNX model not found at {self.model_path}")
        import onnxruntime as ort  # optional dependency — imported lazily

        self._session = ort.InferenceSession(self.model_path, providers=["CPUExecutionProvider"])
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
        feats = np.array(
            [[float((r.get("features") or {}).get(k, 0.0) or 0.0) for k in _FEATURE_ORDER] for r in rows],
            dtype=np.float32,
        )
        outputs = session.run(None, {input_name: feats})
        scores = outputs[0].reshape(-1).tolist()
        return [
            ScoreResult(
                model_id=self.model_id,
                model_version=self.model_version,
                score=float(s),
                risk_band=risk_band(float(s)),
                reason_codes=[],  # Tier A reason codes come from the
                # SHAP/attribution sidecar — populated in Phase 2.
            )
            for s in scores
        ]

    async def health(self) -> bool:
        return self.available


_FEATURE_ORDER = [
    "heart_rate", "respiratory_rate", "systolic_bp",
    "temperature", "spo2", "wbc",
]
