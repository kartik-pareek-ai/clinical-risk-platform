"""Tier-B hot-path scorer — live SAS Viya scoring for /api/v1/score.

Wraps ViyaRestAdapter (CAS table upload → published ASTORE/ModelStore
scoring actionset → scored-table readback) behind the same synchronous
`score(vitals) -> dict` contract as TierAScorer, so the API endpoints
can route between tiers transparently.

Safety properties:
  - Incomplete/non-finite vitals never reach Viya — they get the SAS
    export fallback priors (0.974 / 0.026) exactly like Tier A.
  - The bearer token is only ever sent to a validated https (or
    dev-loopback) base URL — see validate_viya_base_url.
  - CAS scoring tables are created with unique names and dropped
    best-effort after readback; ROW_ID correlates the single row.

`score()` is synchronous by contract (callers run it via
asyncio.to_thread); the underlying CAS calls are async and are driven
on a private event loop per call.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from app.config import Settings
from app.sas.base import ScoreResult
from app.sas.tier_a import (
    FEATURE_ORDER,
    P0_FALLBACK,
    P1_FALLBACK,
    TierAScorer,
)
from app.sas.viya_rest import ViyaRestAdapter

_MODEL_ID = "sepsis-tier-b-viya"


class TierBUnavailableError(RuntimeError):
    """Raised when Viya is not configured or a CAS call fails."""


class TierBViyaScorer:
    """Single-patient Viya/CAS scoring with the SAS output contract."""

    def __init__(
        self,
        settings: Settings,
        adapter: ViyaRestAdapter | None = None,
    ) -> None:
        self.settings = settings
        self.alert_threshold = settings.tier_a_alert_threshold
        if adapter is not None:
            # Test/DI path: an injected adapter is authoritative even
            # when env config is absent.
            self._adapter = adapter
            self._init_error = None
            return
        self._adapter: ViyaRestAdapter | None = None
        self._init_error: str | None = None
        if settings.sas_viya_base_url and settings.sas_viya_user_token:
            try:
                self._adapter = ViyaRestAdapter(settings)
            except (RuntimeError, ValueError) as exc:
                self._init_error = str(exc)

    @property
    def configured(self) -> bool:
        return self._adapter is not None

    @property
    def available(self) -> bool:
        return self.configured

    @property
    def unavailable_reason(self) -> str | None:
        if self._adapter is not None:
            return None
        if self._init_error:
            return self._init_error
        return "SAS_VIYA_BASE_URL / SAS_VIYA_USER_TOKEN not configured"

    def health(self) -> bool:
        """Best-effort CAS reachability probe (short timeout)."""
        if self._adapter is None:
            return False
        try:
            return asyncio.run(self._adapter.health())
        except Exception:
            return False

    # -- contract ---------------------------------------------------------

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
            "model_version": self.settings.sas_viya_model_version or "viya",
            "scoring_tier": "tier_b",
            "explainability": {
                "source": "sas_viya",
                "features": [],
                "note": "attribution unavailable for incomplete vitals",
            },
            "fallback": True,
            "fallback_reason": reason,
        })
        return result

    def _unavailable(self, reason: str) -> dict[str, Any]:
        """Flagged fallback when Viya cannot score — the response is
        honest about not being a real model output."""
        result = self._fallback(f"tier_b_unavailable: {reason}")
        return result

    # -- public API --------------------------------------------------------

    def score(
        self, vitals: dict[str, Any], patient_token: str | None = None
    ) -> dict[str, Any]:
        """Score one patient. `vitals` uses the SAS column names."""
        start = time.perf_counter()
        coerced, reason = TierAScorer._coerce(vitals)
        if reason is not None:
            result = self._fallback(reason)
            result["latency_ms"] = round((time.perf_counter() - start) * 1000, 3)
            return result

        if self._adapter is None:
            result = self._unavailable(self.unavailable_reason or "not configured")
            result["latency_ms"] = round((time.perf_counter() - start) * 1000, 3)
            return result

        row = {
            "patient_token": patient_token,
            "features": {k: coerced[k] for k in FEATURE_ORDER},
        }
        try:
            scored = asyncio.run(self._score_async(row))
        except Exception as exc:
            result = self._unavailable(str(exc)[:300])
            result["latency_ms"] = round((time.perf_counter() - start) * 1000, 3)
            return result

        outs = scored.outputs or {}
        p1 = float(scored.score)
        p0 = _as_float(outs.get("P_SEPSIS_ONSET0"))
        if p0 is None:
            p0 = 1.0 - p1
        result = self._result(p0, p1, self.alert_threshold)
        reason_codes = scored.reason_codes or outs.get("REASON_CODES") or []
        result.update({
            "model_id": _MODEL_ID,
            "model_version": scored.model_version,
            "scoring_tier": "tier_b",
            "explainability": {
                "source": "sas_viya",
                "reason_codes": reason_codes if isinstance(reason_codes, list) else [],
                "note": "attribution is produced by the SAS scoring pipeline",
            },
            "fallback": False,
            "latency_ms": round(scored.latency_ms, 3),
        })
        return result

    async def _score_async(self, row: dict[str, Any]) -> ScoreResult:
        results = await self._adapter.score_batch(  # type: ignore[union-attr]
            [row], task="sepsis_early_warning"
        )
        return results[0]


def _as_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
