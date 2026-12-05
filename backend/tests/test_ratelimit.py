"""Rate-limit middleware tests — token bucket + 429 behaviour."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.security.ratelimit import RateLimitMiddleware, TokenBucket


def _app(limit: int) -> FastAPI:
    app = FastAPI()
    app.add_middleware(
        RateLimitMiddleware, requests_per_window=limit, window_seconds=60.0
    )

    @app.get("/api/v1/ping")
    async def ping():
        return {"ok": True}

    @app.get("/health")
    async def health():
        return {"ok": True}

    return app


def test_bucket_allows_up_to_capacity():
    b = TokenBucket(capacity=3, rate_per_second=1.0)
    assert b.allow() == (True, 0.0)
    assert b.allow()[0] is True
    assert b.allow()[0] is True
    allowed, retry = b.allow()
    assert allowed is False and retry > 0


def test_under_limit_passes():
    c = TestClient(_app(5))
    for _ in range(5):
        assert c.get("/api/v1/ping").status_code == 200


def test_over_limit_returns_429_with_retry_after():
    c = TestClient(_app(2))
    assert c.get("/api/v1/ping").status_code == 200
    assert c.get("/api/v1/ping").status_code == 200
    resp = c.get("/api/v1/ping")
    assert resp.status_code == 429
    assert resp.headers["retry-after"]
    assert "retry_after_seconds" in resp.json()["detail"] or \
        "retry_after_seconds" in resp.json()


def test_keys_are_independent_per_token():
    c = TestClient(_app(1))
    h1 = {"Authorization": "Bearer tok-a"}
    h2 = {"Authorization": "Bearer tok-b"}
    assert c.get("/api/v1/ping", headers=h1).status_code == 200
    assert c.get("/api/v1/ping", headers=h1).status_code == 429
    # A different credential has its own bucket.
    assert c.get("/api/v1/ping", headers=h2).status_code == 200


def test_bearer_scheme_case_shares_bucket():
    """'Bearer T' and 'bearer T' are the same credential — they must not
    mint separate rate-limit buckets."""
    c = TestClient(_app(1))
    assert c.get("/api/v1/ping",
                 headers={"Authorization": "Bearer tok-x"}).status_code == 200
    assert c.get("/api/v1/ping",
                 headers={"Authorization": "bearer tok-x"}).status_code == 429
    # A genuinely different token still gets its own bucket.
    assert c.get("/api/v1/ping",
                 headers={"Authorization": "Bearer tok-y"}).status_code == 200


def test_ip_fallback_when_no_auth():
    c = TestClient(_app(1))
    assert c.get("/api/v1/ping").status_code == 200
    assert c.get("/api/v1/ping").status_code == 429


def test_health_exempt():
    c = TestClient(_app(1))
    c.get("/api/v1/ping")
    # health is outside /api/ anyway; also verify non-api path exempt
    for _ in range(3):
        assert c.get("/health").status_code == 200
