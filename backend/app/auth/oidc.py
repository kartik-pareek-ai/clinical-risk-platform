"""OIDC bearer-token validation via JWKS.

Validates issuer, audience, expiry, and signature. Tenant and role claims
are extracted into a Principal; tenant scoping is additionally enforced by
Postgres RLS — this layer is defense-in-depth, not the sole control.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings, get_settings

_bearer = HTTPBearer(auto_error=True)
_jwks_cache: tuple[str, float, dict[str, Any]] | None = None
_JWKS_TTL_S = 300


@dataclass(frozen=True)
class Principal:
    sub: str
    tenant_id: str
    role: str
    attributes: dict[str, Any]
    mfa_verified: bool


def _fetch_jwks(jwks_url: str) -> dict[str, Any]:
    global _jwks_cache
    now = time.monotonic()
    cached = _jwks_cache
    if cached and cached[0] == jwks_url and now - cached[1] < _JWKS_TTL_S:
        return cached[2]
    resp = httpx.get(jwks_url, timeout=5.0, follow_redirects=False)
    resp.raise_for_status()
    keys = resp.json()
    _jwks_cache = (jwks_url, now, keys)
    return keys


def _decode(credentials: HTTPAuthorizationCredentials, settings: Settings) -> dict[str, Any]:
    token = credentials.credentials

    # Dev-only escape hatch; refused outright in production.
    if not settings.is_production and settings.dev_static_token and token == settings.dev_static_token:
        return {
            "sub": "dev-service",
            "tenant_id": "00000000-0000-0000-0000-000000000001",
            "role": "admin",
            "attributes": {},
        }

    if settings.is_production and not (
        settings.oidc_jwks_url and settings.oidc_issuer and settings.oidc_audience
    ):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "OIDC not fully configured")
    if not settings.oidc_jwks_url:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "OIDC not configured")

    try:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        jwks = _fetch_jwks(settings.oidc_jwks_url)
        key_data = next((k for k in jwks["keys"] if k.get("kid") == kid), None)
        if key_data is None and jwks["keys"]:
            key_data = jwks["keys"][0]
        if key_data is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unknown signing key")
        public_key = jwt.algorithms.RSAAlgorithm.from_jwk(key_data)
        claims = jwt.decode(
            token,
            public_key,
            algorithms=["RS256", "ES256"],
            audience=settings.oidc_audience or None,
            issuer=settings.oidc_issuer or None,
            options={"verify_aud": bool(settings.oidc_audience), "verify_iss": bool(settings.oidc_issuer)},
        )
        return claims
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token") from exc


def get_principal(
    credentials: HTTPAuthorizationCredentials = Depends(_bearer),
    settings: Settings = Depends(get_settings),
) -> Principal:
    claims = _decode(credentials, settings)
    tenant_id = claims.get("tenant_id") or claims.get("org_id") or claims.get("tid")
    if not tenant_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Token lacks tenant claim")
    return Principal(
        sub=claims.get("sub", "unknown"),
        tenant_id=str(tenant_id),
        role=claims.get("role", "viewer"),
        attributes=claims.get("attributes", {}) if isinstance(claims.get("attributes"), dict) else {},
        mfa_verified=bool(claims.get("mfa_verified", False)),
    )


def require_role(*roles: str):
    def _dep(principal: Principal = Depends(get_principal)) -> Principal:
        if principal.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return principal

    return _dep
