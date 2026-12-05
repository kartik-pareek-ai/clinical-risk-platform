"""Hot-path scorer router — picks Tier-A (ONNX) or Tier-B (Viya) for the
synchronous scoring endpoints.

Modes (settings.hot_path_scorer):
  auto   → Tier-B when Viya is configured; on any Tier-B failure the
           request falls through to Tier-A. Tier-A is the default
           whenever Viya is not configured, preserving Phase 2/3
           behavior with zero SAS infrastructure.
  tier_a → ONNX only.
  tier_b → Viya only; unreachable Viya yields flagged fallback priors
           rather than a fabricated score.

The object exposes the same synchronous contract the endpoints already
use: `.available`, `.alert_threshold`, `.score(vitals) -> dict`, plus
`.active_tier` / `.tiers` for health reporting.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Protocol

from app.config import Settings
from app.sas.tier_a import (
    P0_FALLBACK,
    P1_FALLBACK,
    TierAScorer,
)
from app.sas.tier_b import TierBViyaScorer

log = logging.getLogger("hot_path")


class SyncScorer(Protocol):
    """Synchronous scoring contract shared by TierAScorer,
    HotPathScorer, and test doubles injected via app.state."""

    available: bool
    alert_threshold: float

    def score(self, vitals: dict[str, Any]) -> dict[str, Any]: ...


class HotPathScorer:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.mode = settings.hot_path_scorer.lower()
        if self.mode not in {"auto", "tier_a", "tier_b"}:
            raise ValueError(
                f"Unknown HOT_PATH_SCORER '{self.mode}' (expected auto|tier_a|tier_b)"
            )
        self.tier_a = TierAScorer(
            settings.onnx_sepsis_model_path,
            alert_threshold=settings.tier_a_alert_threshold,
            expected_sha256=settings.onnx_model_sha256 or None,
        )
        self.tier_b = TierBViyaScorer(settings)
        self.alert_threshold = settings.tier_a_alert_threshold
        # Circuit breaker for Tier-B: a sustained Viya outage must not
        # add sas_call_timeout_ms to every request before falling
        # through to Tier-A. Breaker state is per-process; the scorer is
        # a singleton on app.state so this is effectively global.
        self._tier_b_failures = 0
        self._tier_b_open_until = 0.0
        self._tier_b_threshold = settings.sas_breaker_failure_threshold
        self._tier_b_reset_s = settings.sas_breaker_reset_timeout_s

    # -- status ------------------------------------------------------------

    @property
    def tiers(self) -> dict[str, str]:
        return {
            "tier_a": "available" if self.tier_a.available else "unavailable",
            "tier_b": (
                "configured" if self.tier_b.configured
                else f"unconfigured ({self.tier_b.unavailable_reason})"
            ),
            "mode": self.mode,
        }

    @property
    def available(self) -> bool:
        if self.mode == "tier_a":
            return self.tier_a.available
        if self.mode == "tier_b":
            return self.tier_b.configured
        # auto: usable if either tier can produce a score. Tier-B always
        # returns *something* (flagged fallback) once configured, and
        # Tier-A covers the unconfigured case.
        return self.tier_a.available or self.tier_b.configured

    # -- scoring ------------------------------------------------------------

    def _unavailable_fallback(self, reason: str) -> dict[str, Any]:
        p0, p1 = P0_FALLBACK, P1_FALLBACK
        predicted = "1" if p1 >= 0.5 else "0"
        return {
            "P_SEPSIS_ONSET0": p0,
            "P_SEPSIS_ONSET1": p1,
            "EM_EVENTPROBABILITY": p1,
            "EM_PROBABILITY": max(p0, p1),
            "I_SEPSIS_ONSET": predicted,
            "EM_CLASSIFICATION": predicted,
            "TIER_A_ALERT": p1 >= self.alert_threshold,
            "alert_threshold": self.alert_threshold,
            "model_id": "hot-path-fallback",
            "model_version": "none",
            "scoring_tier": "fallback",
            "explainability": {"features": [], "note": reason},
            "fallback": True,
            "fallback_reason": reason,
            "latency_ms": 0.0,
        }

    def _tier_b_failure(self) -> None:
        self._tier_b_failures += 1
        if self._tier_b_failures >= self._tier_b_threshold:
            self._tier_b_open_until = time.monotonic() + self._tier_b_reset_s
            log.warning(
                "tier_b circuit opened for %.0fs after %d failures",
                self._tier_b_reset_s, self._tier_b_failures,
            )

    def _tier_b_outcome(self, result: dict[str, Any]) -> None:
        """Account an accepted Tier-B result.

        - Real score → reset the breaker.
        - tier_b_unavailable → count toward the breaker.
        - Input-driven fallback (missing vitals) → Viya was never
          contacted, so breaker state is left UNCHANGED — otherwise
          interleaved bad requests would erase failure history during
          a sustained outage."""
        reason = str(result.get("fallback_reason", ""))
        if result.get("fallback"):
            if reason.startswith("tier_b_unavailable"):
                self._tier_b_failure()
        else:
            self._tier_b_failures = 0
            self._tier_b_open_until = 0.0

    def score(
        self, vitals: dict[str, Any], patient_token: str | None = None
    ) -> dict[str, Any]:
        start = time.perf_counter()

        def _elapsed() -> float:
            return round((time.perf_counter() - start) * 1000, 3)

        # Tier-B first when the mode allows it and the breaker is
        # closed. In `auto` a flagged fallback (Viya down / incomplete
        # vitals) is not accepted — Tier-A gets the request instead. In
        # `tier_b` mode whatever Tier-B returns is final: real score or
        # honestly-flagged fallback priors.
        tier_b_open = time.monotonic() < self._tier_b_open_until
        if self.mode in {"auto", "tier_b"} and self.tier_b.configured:
            if tier_b_open:
                if self.mode == "tier_b":
                    fallback = self._unavailable_fallback(
                        "tier_b circuit open — Viya unreachable"
                    )
                    fallback["latency_ms"] = _elapsed()
                    return fallback
            else:
                try:
                    result = self.tier_b.score(
                        vitals, patient_token=patient_token
                    )
                except Exception as exc:  # noqa: BLE001 — degrade, never 500
                    log.warning("tier_b scoring raised: %s", exc)
                    result = None
                if result is not None and (
                    self.mode == "tier_b" or not result.get("fallback")
                ):
                    self._tier_b_outcome(result)
                    result.setdefault("scoring_tier", "tier_b")
                    result["latency_ms"] = _elapsed()
                    return result
                # auto + flagged fallback, or tier_b exception → count
                # only genuine Viya failures toward the breaker.
                if result is None or str(
                    result.get("fallback_reason", "")
                ).startswith("tier_b_unavailable"):
                    self._tier_b_failure()

        if self.mode in {"auto", "tier_a"} and self.tier_a.available:
            try:
                result = self.tier_a.score(vitals)
            except Exception as exc:  # noqa: BLE001 — ONNX load/inference failure
                log.warning("tier_a scoring raised: %s", exc)
                if self.mode == "tier_a":
                    raise
            else:
                result["scoring_tier"] = "tier_a"
                result["latency_ms"] = _elapsed()
                return result

        # Nothing produced a real score — flagged priors, never a
        # fabricated model output.
        reason = "no scoring tier available"
        if self.mode == "tier_b" and not self.tier_b.configured:
            reason = (
                getattr(self.tier_b, "unavailable_reason", None) or reason
            )
        fallback = self._unavailable_fallback(reason)
        fallback["latency_ms"] = _elapsed()
        return fallback
