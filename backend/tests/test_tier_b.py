"""Tier-B hot-path scorer tests — ViyaRestAdapter driven against the
in-process mock_viya ASGI app, no live SAS required."""

from __future__ import annotations

import httpx
import pytest

from app.config import Settings
from app.sas.mock_viya import app as mock_viya_app
from app.sas.tier_b import TierBViyaScorer
from app.sas.viya_rest import ViyaRestAdapter


def _settings(**kw) -> Settings:
    base = dict(
        _env_file=None,
        app_env="test",
        sas_viya_base_url="http://viya-mock",
        sas_viya_user_token="test-token",
        sas_viya_model_version="1.2.3",
        sas_call_timeout_ms=5000,
    )
    base.update(kw)
    return Settings(**base)


def _scorer(**kw) -> TierBViyaScorer:
    settings = _settings(**kw)
    client = httpx.AsyncClient(
        base_url=settings.sas_viya_base_url,
        transport=httpx.ASGITransport(app=mock_viya_app),
    )
    adapter = ViyaRestAdapter(settings, client=client)
    return TierBViyaScorer(settings, adapter=adapter)


HIGH_RISK = {"SPO2": 88, "SYSTOLIC_BP": 85, "TEMPERATURE": 39.2, "WBC": 18.0}
LOW_RISK = {"SPO2": 99, "SYSTOLIC_BP": 125, "TEMPERATURE": 36.8, "WBC": 7.0}


def test_tier_b_scores_against_mock_viya():
    scorer = _scorer()
    result = scorer.score(HIGH_RISK, patient_token="pt-1")
    assert result["scoring_tier"] == "tier_b"
    assert result["fallback"] is False
    assert result["model_id"] == "sepsis-tier-b-viya"
    assert result["model_version"] == "1.2.3"
    for key in ("P_SEPSIS_ONSET0", "P_SEPSIS_ONSET1", "EM_EVENTPROBABILITY",
                "EM_PROBABILITY", "I_SEPSIS_ONSET", "EM_CLASSIFICATION",
                "TIER_A_ALERT", "explainability", "latency_ms"):
        assert key in result
    # Mock emits P_SEPSIS_ONSET1 = SCORE; high-risk vitals must outscore low.
    low = scorer.score(LOW_RISK)
    assert result["P_SEPSIS_ONSET1"] > low["P_SEPSIS_ONSET1"]


def test_tier_b_incomplete_vitals_fall_back_without_calling_viya():
    scorer = _scorer()
    result = scorer.score({"SPO2": 98})
    assert result["fallback"] is True
    assert result["P_SEPSIS_ONSET1"] == pytest.approx(0.026)
    assert result["P_SEPSIS_ONSET0"] == pytest.approx(0.974)
    assert "missing" in result["fallback_reason"]


def test_tier_b_unconfigured_returns_flagged_fallback():
    settings = _settings(sas_viya_base_url="", sas_viya_user_token="")
    scorer = TierBViyaScorer(settings)
    assert scorer.available is False
    result = scorer.score(HIGH_RISK)
    assert result["fallback"] is True
    assert result["fallback_reason"].startswith("tier_b_unavailable")
    assert result["P_SEPSIS_ONSET1"] == pytest.approx(0.026)


def test_tier_b_bad_base_url_does_not_raise():
    """A malformed SAS_VIYA_BASE_URL must degrade to unconfigured, not
    crash scorer construction."""
    settings = _settings(sas_viya_base_url="ftp://evil.example.com")
    scorer = TierBViyaScorer(settings)
    assert scorer.configured is False
    assert scorer.unavailable_reason


def test_tier_b_cleartext_non_loopback_rejected():
    settings = _settings(sas_viya_base_url="http://sas.example.com")
    scorer = TierBViyaScorer(settings)
    assert scorer.configured is False
    assert "https" in scorer.unavailable_reason


def test_tier_b_health_against_mock():
    scorer = _scorer()
    assert scorer.health() is True


def test_tier_b_health_unconfigured():
    settings = _settings(sas_viya_base_url="", sas_viya_user_token="")
    scorer = TierBViyaScorer(settings)
    assert scorer.health() is False


def _scorer_with_app(app, **kw) -> TierBViyaScorer:
    settings = _settings(**kw)
    client = httpx.AsyncClient(
        base_url=settings.sas_viya_base_url,
        transport=httpx.ASGITransport(app=app),
        timeout=settings.sas_call_timeout_ms / 1000,
    )
    return TierBViyaScorer(settings, adapter=ViyaRestAdapter(settings, client=client))


def test_tier_b_auth_failure_returns_flagged_fallback():
    """A 401/403 from Viya (expired or rejected bearer token) must
    surface as a flagged fallback, never an exception to the caller."""

    async def deny(scope, receive, send):
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b"{}"})

    scorer = _scorer_with_app(deny)
    result = scorer.score(HIGH_RISK)
    assert result["fallback"] is True
    assert result["fallback_reason"].startswith("tier_b_unavailable")
    assert result["P_SEPSIS_ONSET1"] == pytest.approx(0.026)
    assert result["P_SEPSIS_ONSET0"] == pytest.approx(0.974)
    assert scorer.health() is False


def test_tier_b_timeout_returns_flagged_fallback():
    """A hung Viya endpoint must hit the configured call timeout and
    degrade to flagged priors instead of blocking the hot path.

    Uses a real TCP sink that accepts connections but never responds —
    ASGITransport does not enforce httpx timeouts, so an in-process
    app cannot exercise this path."""
    import socket
    import threading
    import time

    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def sink():
        srv.settimeout(0.5)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(0.2)
            # Hold the connection open without ever responding for a
            # fixed period — a socket.timeout while reading just means
            # "still silent", not "peer went away".
            deadline = time.monotonic() + 3.0
            try:
                while time.monotonic() < deadline and not stop.is_set():
                    try:
                        if not conn.recv(4096):
                            break
                    except socket.timeout:
                        continue
            except OSError:
                pass
            finally:
                conn.close()

    thread = threading.Thread(target=sink, daemon=True)
    thread.start()

    try:
        settings = _settings(
            sas_viya_base_url=f"http://127.0.0.1:{port}",
            sas_call_timeout_ms=200,
        )
        # Real HTTP client (no ASGI transport) so timeouts apply.
        client = httpx.AsyncClient(
            base_url=settings.sas_viya_base_url,
            headers={"Authorization": "Bearer test-token"},
            timeout=settings.sas_call_timeout_ms / 1000,
        )
        scorer = TierBViyaScorer(
            settings, adapter=ViyaRestAdapter(settings, client=client)
        )
        start = time.perf_counter()
        result = scorer.score(HIGH_RISK)
        elapsed = time.perf_counter() - start
        assert result["fallback"] is True
        assert result["fallback_reason"].startswith("tier_b_unavailable")
        # The 200 ms client timeout must end the call well before the
        # sink's 3 s hold — a closed-connection error would also produce
        # a fallback, so only the elapsed bound proves a timeout fired.
        assert elapsed < 1.5
    finally:
        stop.set()
        srv.close()
        thread.join(timeout=5)


def test_tier_b_sequential_scores_real_http(tmp_path):
    """Regression: the cached scorer must not reuse an httpx.AsyncClient
    across asyncio.run event loops. Two sequential scores against a
    real HTTP server (live mock_viya on a loopback port) must both
    succeed — a pooled keep-alive connection bound to a closed loop
    would fail the second call."""
    import socket
    import threading
    import time

    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    server = uvicorn.Server(
        uvicorn.Config(mock_viya_app, host="127.0.0.1", port=port,
                       log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started

    try:
        # No injected adapter — exercises the per-call client lifecycle.
        settings = _settings(
            sas_viya_base_url=f"http://127.0.0.1:{port}",
        )
        scorer = TierBViyaScorer(settings)
        first = scorer.score(HIGH_RISK)
        second = scorer.score(LOW_RISK)
        assert first["fallback"] is False
        assert second["fallback"] is False
        assert first["P_SEPSIS_ONSET1"] > second["P_SEPSIS_ONSET1"]
        assert scorer.health() is True
    finally:
        server.should_exit = True
        thread.join(timeout=5)
