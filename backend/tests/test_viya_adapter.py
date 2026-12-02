"""Tier-B adapter tested end-to-end against the in-process Viya mock."""

import httpx
import pytest

from app.config import Settings
from app.sas.mock_viya import app as mock_viya_app
from app.sas.viya_rest import ViyaRestAdapter


def _adapter() -> ViyaRestAdapter:
    settings = Settings(
        sas_viya_base_url="http://viya-mock",
        sas_viya_user_token="test-token",
        sas_call_timeout_ms=5000,
    )
    client = httpx.AsyncClient(
        base_url="http://viya-mock",
        transport=httpx.ASGITransport(app=mock_viya_app),
    )
    return ViyaRestAdapter(settings, client=client)


def high_risk_row():
    return {"patient_token": "pt-a", "features": {
        "heart_rate": 130, "respiratory_rate": 30, "systolic_bp": 85,
        "temperature": 39.2, "spo2": 88, "wbc": 18.0,
    }}


def low_risk_row():
    return {"patient_token": "pt-b", "features": {
        "heart_rate": 72, "respiratory_rate": 14, "systolic_bp": 125,
        "temperature": 36.8, "spo2": 99, "wbc": 7.0,
    }}


@pytest.mark.asyncio
async def test_score_batch_against_mock_viya():
    adapter = _adapter()
    try:
        results = await adapter.score_batch([high_risk_row(), low_risk_row()])
    finally:
        await adapter.aclose()
    assert len(results) == 2
    assert results[0].score > results[1].score
    assert results[0].risk_band in {"high", "critical", "moderate"}
    assert results[0].reason_codes


@pytest.mark.asyncio
async def test_health_against_mock_viya():
    adapter = _adapter()
    try:
        assert await adapter.health()
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_model_repository_listing():
    transport = httpx.ASGITransport(app=mock_viya_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://viya-mock") as c:
        resp = await c.get("/modelRepository/models")
    assert resp.status_code == 200
    models = resp.json()["models"]
    assert any(m["task"] == "sepsis_early_warning" for m in models)


def test_rejects_cleartext_non_loopback_base_url():
    settings = Settings(
        app_env="production",
        sas_viya_base_url="http://sas.internal.example.com",
        sas_viya_user_token="t",
    )
    with pytest.raises(RuntimeError, match="https://"):
        ViyaRestAdapter(settings)


def test_rejects_cleartext_mock_host_in_production():
    settings = Settings(
        app_env="production",
        sas_viya_base_url="http://viya-mock",
        sas_viya_user_token="t",
    )
    with pytest.raises(RuntimeError, match="https://"):
        ViyaRestAdapter(settings)


@pytest.mark.asyncio
async def test_allows_cleartext_mock_host_in_dev():
    settings = Settings(
        app_env="development",
        sas_viya_base_url="http://viya-mock",
        sas_viya_user_token="t",
    )
    adapter = ViyaRestAdapter(settings)
    await adapter.aclose()


@pytest.mark.parametrize("bad_path", [
    "http://evil.example.com/cas",
    "//evil.example.com/cas",
    "cas-shared-default-http/",
    "ftp://x/y",
])
def test_rejects_non_relative_cas_path(bad_path):
    settings = Settings(
        sas_viya_base_url="https://viya.example.com",
        sas_viya_user_token="t",
        sas_cas_http_path=bad_path,
    )
    with pytest.raises(RuntimeError, match="server-relative"):
        ViyaRestAdapter(settings)


@pytest.mark.asyncio
async def test_allows_https_base_url():
    settings = Settings(
        sas_viya_base_url="https://od-learner.example.com",
        sas_viya_user_token="t",
    )
    adapter = ViyaRestAdapter(settings)
    await adapter.aclose()
