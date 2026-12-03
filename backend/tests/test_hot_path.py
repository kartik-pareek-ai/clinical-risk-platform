"""HotPathScorer routing tests — tier selection, fallback chains, and
the flagged-priors safety net."""

from __future__ import annotations

import httpx
import pytest

from app.config import Settings
from app.sas.hot_path import HotPathScorer
from app.sas.mock_viya import app as mock_viya_app
from app.sas.tier_b import TierBViyaScorer
from app.sas.viya_rest import ViyaRestAdapter

VITALS = {"SPO2": 88, "SYSTOLIC_BP": 85, "TEMPERATURE": 39.2, "WBC": 18.0}


def _settings(**kw) -> Settings:
    base = dict(
        _env_file=None,
        app_env="test",
        onnx_sepsis_model_path="/nonexistent/model.onnx",
        sas_viya_base_url="",
        sas_viya_user_token="",
    )
    base.update(kw)
    return Settings(**base)


class _FakeTier:
    def __init__(self, available=True, result=None, raises=False):
        self.available = available
        self._result = result or {"P_SEPSIS_ONSET1": 0.5, "fallback": False}
        self._raises = raises
        self.calls = 0

    def score(self, vitals, patient_token=None):
        self.calls += 1
        if self._raises:
            raise RuntimeError("boom")
        return dict(self._result)


def _hotpath(settings: Settings) -> HotPathScorer:
    hp = HotPathScorer(settings)
    # Replace the real ONNX scorer — artifact presence varies by env.
    hp.tier_a = _FakeTier(available=False)
    hp.tier_b = _FakeTier(available=False)
    hp.tier_b.configured = False
    return hp


def test_auto_without_any_tier_is_unavailable():
    hp = _hotpath(_settings(hot_path_scorer="auto"))
    assert hp.available is False


def test_tier_a_mode_uses_onnx_only():
    hp = _hotpath(_settings(hot_path_scorer="tier_a"))
    hp.tier_a = _FakeTier(available=True, result={"P_SEPSIS_ONSET1": 0.7})
    hp.tier_b = _FakeTier(available=True)
    hp.tier_b.configured = True
    result = hp.score(VITALS)
    assert result["scoring_tier"] == "tier_a"
    assert hp.tier_b.calls == 0


def test_tier_b_mode_prefers_viya():
    hp = _hotpath(_settings(hot_path_scorer="tier_b"))
    hp.tier_a = _FakeTier(available=True)
    hp.tier_b = _FakeTier(available=True, result={"P_SEPSIS_ONSET1": 0.9})
    hp.tier_b.configured = True
    result = hp.score(VITALS)
    assert result["scoring_tier"] == "tier_b"
    assert result["P_SEPSIS_ONSET1"] == 0.9
    assert hp.tier_a.calls == 0


def test_tier_b_mode_unconfigured_returns_flagged_priors():
    hp = _hotpath(_settings(hot_path_scorer="tier_b"))
    result = hp.score(VITALS)
    assert result["fallback"] is True
    assert result["scoring_tier"] == "fallback"
    assert result["P_SEPSIS_ONSET1"] == pytest.approx(0.026)


def test_auto_falls_back_to_tier_a_when_tier_b_flagged():
    hp = _hotpath(_settings(hot_path_scorer="auto"))
    hp.tier_b = _FakeTier(
        result={"P_SEPSIS_ONSET1": 0.026, "fallback": True,
                "fallback_reason": "tier_b_unavailable: down"}
    )
    hp.tier_b.configured = True
    hp.tier_a = _FakeTier(available=True, result={"P_SEPSIS_ONSET1": 0.4})
    result = hp.score(VITALS)
    assert result["scoring_tier"] == "tier_a"
    assert result["P_SEPSIS_ONSET1"] == 0.4


def test_auto_falls_back_to_tier_a_when_tier_b_raises():
    hp = _hotpath(_settings(hot_path_scorer="auto"))
    hp.tier_b = _FakeTier(raises=True)
    hp.tier_b.configured = True
    hp.tier_a = _FakeTier(available=True, result={"P_SEPSIS_ONSET1": 0.3})
    result = hp.score(VITALS)
    assert result["scoring_tier"] == "tier_a"


def test_auto_real_score_from_tier_b_short_circuits():
    hp = _hotpath(_settings(hot_path_scorer="auto"))
    hp.tier_b = _FakeTier(result={"P_SEPSIS_ONSET1": 0.8, "fallback": False})
    hp.tier_b.configured = True
    hp.tier_a = _FakeTier(available=True)
    result = hp.score(VITALS)
    assert result["scoring_tier"] == "tier_b"
    assert hp.tier_a.calls == 0


def test_auto_all_down_returns_flagged_priors():
    hp = _hotpath(_settings(hot_path_scorer="auto"))
    hp.tier_b = _FakeTier(raises=True)
    hp.tier_b.configured = True
    hp.tier_a = _FakeTier(available=True, raises=True)
    result = hp.score(VITALS)
    assert result["fallback"] is True
    assert result["scoring_tier"] == "fallback"
    assert result["P_SEPSIS_ONSET1"] == pytest.approx(0.026)


def test_auto_breaker_skips_tier_b_after_threshold():
    """Sustained tier_b_unavailable results open the circuit — later
    requests go straight to Tier-A instead of paying the Viya timeout."""
    hp = _hotpath(_settings(
        hot_path_scorer="auto",
        sas_breaker_failure_threshold=3,
        sas_breaker_reset_timeout_s=60,
    ))
    hp.tier_b = _FakeTier(result={
        "P_SEPSIS_ONSET1": 0.026, "fallback": True,
        "fallback_reason": "tier_b_unavailable: connection refused",
    })
    hp.tier_b.configured = True
    hp.tier_a = _FakeTier(available=True, result={"P_SEPSIS_ONSET1": 0.4})

    for _ in range(3):
        hp.score(VITALS)
    assert hp.tier_b.calls == 3

    result = hp.score(VITALS)  # breaker now open
    assert result["scoring_tier"] == "tier_a"
    assert hp.tier_b.calls == 3  # Tier-B not attempted


def test_tier_b_mode_breaker_open_returns_flagged_priors():
    hp = _hotpath(_settings(
        hot_path_scorer="tier_b",
        sas_breaker_failure_threshold=1,
        sas_breaker_reset_timeout_s=60,
    ))
    hp.tier_b = _FakeTier(result={
        "P_SEPSIS_ONSET1": 0.026, "fallback": True,
        "fallback_reason": "tier_b_unavailable: down",
    })
    hp.tier_b.configured = True
    hp.score(VITALS)  # opens the breaker (threshold=1)
    result = hp.score(VITALS)
    assert result["fallback"] is True
    assert "circuit open" in result["fallback_reason"]
    assert hp.tier_b.calls == 1


def test_auto_missing_vitals_fallback_does_not_trip_breaker():
    """Input-driven fallbacks (missing vitals) are not Viya failures —
    they must not count toward the circuit breaker."""
    hp = _hotpath(_settings(
        hot_path_scorer="auto",
        sas_breaker_failure_threshold=2,
        sas_breaker_reset_timeout_s=60,
    ))
    hp.tier_b = _FakeTier(result={
        "P_SEPSIS_ONSET1": 0.026, "fallback": True,
        "fallback_reason": "missing SPO2",
    })
    hp.tier_b.configured = True
    hp.tier_a = _FakeTier(available=True, result={"P_SEPSIS_ONSET1": 0.4})
    for _ in range(5):
        hp.score(VITALS)
    assert hp.tier_b.calls == 5  # never skipped — not a Viya failure


def test_tier_b_mode_input_fallback_preserves_failure_count():
    """Missing-vitals fallbacks never contact Viya — they must not
    reset the breaker's failure history during an outage."""
    class _Seq:
        configured = True
        available = True

        def __init__(self, results):
            self.results = list(results)
            self.calls = 0

        def score(self, vitals, patient_token=None):
            self.calls += 1
            return self.results.pop(0)

    hp = _hotpath(_settings(
        hot_path_scorer="tier_b",
        sas_breaker_failure_threshold=3,
        sas_breaker_reset_timeout_s=60,
    ))
    hp.tier_b = _Seq([
        {"P_SEPSIS_ONSET1": 0.026, "fallback": True,
         "fallback_reason": "tier_b_unavailable: down"},
        {"P_SEPSIS_ONSET1": 0.026, "fallback": True,
         "fallback_reason": "tier_b_unavailable: down"},
        {"P_SEPSIS_ONSET1": 0.026, "fallback": True,
         "fallback_reason": "missing SPO2"},   # input-driven, no Viya call
        {"P_SEPSIS_ONSET1": 0.026, "fallback": True,
         "fallback_reason": "tier_b_unavailable: down"},
    ])
    hp.score(VITALS)
    hp.score(VITALS)
    hp.score(VITALS)
    assert hp._tier_b_failures == 2  # input fallback did not reset
    hp.score(VITALS)
    assert hp._tier_b_failures == 3
    assert hp._tier_b_open_until > 0  # breaker opened


def test_invalid_mode_rejected():
    with pytest.raises(ValueError, match="HOT_PATH_SCORER"):
        HotPathScorer(_settings(hot_path_scorer="bogus"))


def test_auto_with_live_mock_viya_scores_tier_b():
    """End-to-end: auto mode + configured Viya → real Tier-B score via
    the mock CAS server, no ONNX artifact required."""
    settings = _settings(
        hot_path_scorer="auto",
        sas_viya_base_url="http://viya-mock",
        sas_viya_user_token="tok",
        sas_viya_model_version="9.9.9",
    )
    client = httpx.AsyncClient(
        base_url=settings.sas_viya_base_url,
        transport=httpx.ASGITransport(app=mock_viya_app),
    )
    adapter = ViyaRestAdapter(settings, client=client)
    # Build the router without Viya env so it doesn't open a real
    # httpx client, then inject the mock-backed Tier-B scorer.
    hp = HotPathScorer(_settings(hot_path_scorer="auto"))
    hp.tier_b = TierBViyaScorer(settings, adapter=adapter)
    hp.tier_a = _FakeTier(available=False)
    result = hp.score(VITALS)
    assert result["scoring_tier"] == "tier_b"
    assert result["fallback"] is False
    assert result["model_version"] == "9.9.9"
