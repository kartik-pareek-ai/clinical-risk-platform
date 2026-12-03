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
import math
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
from app.sas.viya_rest import (
    ViyaRestAdapter,
    validate_viya_base_url,
    validate_viya_paths,
)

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
        # An injected adapter is used as-is (tests/DI). Otherwise a fresh
        # ViyaRestAdapter — and its httpx.AsyncClient — is created inside
        # each asyncio.run scope and closed before it returns: pooled
        # keep-alive connections must never outlive the event loop that
        # created them.
        self._injected_adapter = adapter
        self._init_error: str | None = None
        if adapter is None:
            if settings.sas_viya_base_url and settings.sas_viya_user_token:
                try:
                    validate_viya_base_url(settings)
                    validate_viya_paths(settings)
                except (RuntimeError, ValueError) as exc:
                    self._init_error = str(exc)
            else:
                self._init_error = (
                    "SAS_VIYA_BASE_URL / SAS_VIYA_USER_TOKEN not configured"
                )

    @property
    def configured(self) -> bool:
        return self._injected_adapter is not None or self._init_error is None

    @property
    def available(self) -> bool:
        return self.configured

    @property
    def unavailable_reason(self) -> str | None:
        if self.configured:
            return None
        return self._init_error or "not configured"

    def _call(self, coro):
        """Run `coro` on a fresh adapter owned by this call."""
        if self._injected_adapter is not None:
            return coro(self._injected_adapter)

        async def _run():
            adapter = ViyaRestAdapter(self.settings)
            try:
                return await coro(adapter)
            finally:
                await adapter.aclose()

        return _run()

    def health(self) -> bool:
        """Best-effort CAS reachability probe (short timeout)."""
        if not self.configured:
            return False
        try:
            return asyncio.run(self._call(lambda a: a.health()))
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

        if not self.configured:
            result = self._unavailable(self.unavailable_reason or "not configured")
            result["latency_ms"] = round((time.perf_counter() - start) * 1000, 3)
            return result

        row = {
            "patient_token": patient_token,
            "features": {k: coerced[k] for k in FEATURE_ORDER},
        }
        try:
            scored = asyncio.run(
                self._call(
                    lambda a: self._score_row(a, row)
                )
            )
        except Exception as exc:
            result = self._unavailable(str(exc)[:300])
            result["latency_ms"] = round((time.perf_counter() - start) * 1000, 3)
            return result

        outs = scored.outputs or {}
        p1 = float(scored.score)
        p0 = _as_float(outs.get("P_SEPSIS_ONSET0"))
        # A supplied class-0 must be finite and in range — NaN or
        # out-of-range engine output falls back to the complement of
        # the validated event probability rather than reaching JSON.
        if p0 is None or not math.isfinite(p0) or not 0.0 <= p0 <= 1.0:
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

    @staticmethod
    async def _score_row(
        adapter: ViyaRestAdapter, row: dict[str, Any]
    ) -> ScoreResult:
        results = await adapter.score_batch(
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
