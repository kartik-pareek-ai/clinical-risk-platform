import asyncio

from app.config import Settings
from app.sas.base import risk_band
from app.sas.mock import MockScoringAdapter, _score_one
from app.sas.factory import get_scoring_adapter


def high_risk_row():
    return {"features": {
        "heart_rate": 130, "respiratory_rate": 30, "systolic_bp": 85,
        "temperature": 39.2, "spo2": 88, "wbc": 18.0,
    }}


def low_risk_row():
    return {"features": {
        "heart_rate": 72, "respiratory_rate": 14, "systolic_bp": 125,
        "temperature": 36.8, "spo2": 99, "wbc": 7.0,
    }}


def test_risk_band_thresholds():
    assert risk_band(0.9) == "critical"
    assert risk_band(0.7) == "high"
    assert risk_band(0.5) == "moderate"
    assert risk_band(0.1) == "low"


def test_mock_adapter_high_vs_low():
    high, _ = _score_one(high_risk_row())
    low, _ = _score_one(low_risk_row())
    assert high > low


def test_mock_adapter_reason_codes_present():
    _, reasons = _score_one(high_risk_row())
    assert reasons, "expected reason codes for abnormal vitals"
    assert all("feature" in r and "direction" in r for r in reasons)


def test_factory_selects_mock():
    s = Settings(scoring_adapter="mock")
    assert isinstance(get_scoring_adapter(s), MockScoringAdapter)


def test_hypotension_and_hypoxia_raise_risk():
    base = low_risk_row()["features"]
    _, base_reasons = _score_one({"features": base})
    for feature, worse in (("systolic_bp", 80.0), ("spo2", 88.0)):
        worse_feats = dict(base)
        worse_feats[feature] = worse
        worse_score, worse_reasons = _score_one({"features": worse_feats})
        base_score, _ = _score_one({"features": base})
        assert worse_score > base_score, f"lower {feature} must raise risk"
        dirns = {r["feature"]: r["direction"] for r in worse_reasons}
        assert dirns.get(feature) == "increases_risk"


def test_factory_rejects_unknown():
    import pytest

    with pytest.raises(ValueError):
        get_scoring_adapter(Settings(scoring_adapter="bogus"))


def test_mock_score_batch_async():
    async def run():
        adapter = MockScoringAdapter()
        results = await adapter.score_batch([high_risk_row(), low_risk_row()])
        assert len(results) == 2
        assert results[0].score > results[1].score
        assert results[0].model_version == "0.1.0"

    asyncio.run(run())
