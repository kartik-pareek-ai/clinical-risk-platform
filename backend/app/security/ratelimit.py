"""In-process token-bucket rate limiting (gap-analysis S1).

Every /api/v1 request consumes one token keyed by the caller's bearer
token hash (falling back to client IP). ONNX inference and FHIR ingest
are CPU/IO-bound — unthrottled endpoints are a trivial DoS vector.

Scope note: counters live in process memory, so limits are per-replica.
For multi-replica deployments either front the API with an edge/API
gateway limiter or move this to a shared Redis bucket — documented in
docs/PRODUCTION_GAP_ANALYSIS.md.
"""

from __future__ import annotations

import hashlib
import math
import time
from collections import OrderedDict
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

_MAX_KEYS = 50_000  # bound memory; oldest idle keys evicted first


class TokenBucket:
    """capacity tokens, refilled at `rate` tokens/second."""

    def __init__(self, capacity: int, rate_per_second: float) -> None:
        self.capacity = float(capacity)
        self.rate = rate_per_second
        self.tokens = float(capacity)
        self.updated = time.monotonic()

    def allow(self) -> tuple[bool, float]:
        """Consume one token. Returns (allowed, retry_after_seconds)."""
        now = time.monotonic()
        self.tokens = min(
            self.capacity, self.tokens + (now - self.updated) * self.rate
        )
        self.updated = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True, 0.0
        return False, (1.0 - self.tokens) / self.rate


class RateLimitMiddleware(BaseHTTPMiddleware):
    """429s requests that exceed `requests_per_window` per window."""

    def __init__(
        self,
        app: Any,
        requests_per_window: int = 120,
        window_seconds: float = 60.0,
        exempt_paths: tuple[str, ...] = ("/health", "/healthz", "/ready"),
    ) -> None:
        super().__init__(app)
        self.requests_per_window = requests_per_window
        self.window_seconds = window_seconds
        self.exempt_paths = exempt_paths
        # OrderedDict gives cheap LRU-ish eviction of idle keys.
        self._buckets: OrderedDict[str, TokenBucket] = OrderedDict()

    def _key(self, request: Request) -> str:
        auth = request.headers.get("authorization", "")
        if auth:
            # Hash only the bearer credential — the scheme spelling is
            # case-insensitive ("Bearer"/"bearer" are the same credential
            # to HTTPBearer), so hashing the raw header would let a caller
            # mint fresh buckets by varying scheme case.
            scheme, _, token = auth.partition(" ")
            credential = token if scheme.lower() == "bearer" and token else auth
            return "tok:" + hashlib.sha256(credential.encode()).hexdigest()[:32]
        client = request.client.host if request.client else "unknown"
        return f"ip:{client}"

    def _bucket(self, key: str) -> TokenBucket:
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= _MAX_KEYS:
                self._buckets.popitem(last=False)
            bucket = TokenBucket(
                capacity=self.requests_per_window,
                rate_per_second=self.requests_per_window / self.window_seconds,
            )
            self._buckets[key] = bucket
        else:
            self._buckets.move_to_end(key)
        return bucket

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if not path.startswith("/api/") or path in self.exempt_paths:
            return await call_next(request)
        allowed, retry_after = self._bucket(self._key(request)).allow()
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={
                    "detail": "Rate limit exceeded",
                    "retry_after_seconds": round(retry_after, 1),
                },
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            )
        return await call_next(request)
