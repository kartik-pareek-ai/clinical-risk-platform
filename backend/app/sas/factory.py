"""Adapter factory — selects the scoring backend from settings.

mock      → deterministic simulator (dev/CI)
onnx      → Tier A hot path, ONNX Runtime on exported SAS Model Manager artifacts
viya_rest → Tier B live SAS Viya over cas-shared-default-http
"""

from __future__ import annotations

from app.config import Settings
from app.sas.base import ScoringAdapter
from app.sas.mock import MockScoringAdapter
from app.sas.onnx_runtime import OnnxScoringAdapter
from app.sas.viya_rest import ViyaRestAdapter


def get_scoring_adapter(settings: Settings) -> ScoringAdapter:
    mode = settings.scoring_adapter.lower()
    if settings.app_env == "production" and mode == "mock":
        raise ValueError("Mock scoring adapter is not permitted in production")
    if mode == "onnx":
        return OnnxScoringAdapter(settings)
    if mode == "viya_rest":
        return ViyaRestAdapter(settings)
    if mode == "mock":
        return MockScoringAdapter()
    raise ValueError(f"Unknown SCORING_ADAPTER '{mode}' (expected mock|onnx|viya_rest)")
