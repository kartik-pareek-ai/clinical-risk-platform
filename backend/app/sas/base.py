"""Pluggable scoring adapter contract.

Three tiers per the approved architecture:
  - ONNX runtime (Tier A): sub-50ms in-process inference from a model
    exported out of SAS Model Manager. SAS Viya remains the model factory
    and governance source of truth.
  - Viya REST (Tier B): live scoring against SAS Viya for Learners /
    Viya deployments via cas-shared-default-http + Model Repository API,
    authenticated with an interactive user Bearer token.
  - Mock: deterministic local simulator for dev/CI — replicates the
    adapter contract and reason-code shape exactly.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class ScoreResult:
    model_id: str
    model_version: str
    score: float                      # 0..1 — P(event), i.e. P_SEPSIS_ONSET1
    risk_band: str                    # low | moderate | high | critical
    reason_codes: list[dict[str, Any]] = field(default_factory=list)
    champion_flag: bool = True
    latency_ms: float = 0.0
    # Raw scoring-engine output columns (P_SEPSIS_ONSET0/1, EM_*, …) so
    # callers can rebuild the full SAS export contract without a second
    # round-trip. Empty for adapters that only return a scalar score.
    outputs: dict[str, Any] = field(default_factory=dict)


class ScoringAdapter(Protocol):
    model_id: str

    async def score_batch(
        self, rows: list[dict[str, Any]], task: str = "sepsis_early_warning"
    ) -> list[ScoreResult]: ...

    async def health(self) -> bool: ...


def feature_hash(features: dict[str, Any]) -> str:
    """Stable provenance hash — canonical JSON (sorted keys, compact
    separators), same construction as the audit payload hash so hashes
    reproduce across processes and Python versions."""
    import json

    canonical = json.dumps(
        features or {}, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


def risk_band(score: float) -> str:
    if score >= 0.80:
        return "critical"
    if score >= 0.60:
        return "high"
    if score >= 0.35:
        return "moderate"
    return "low"
