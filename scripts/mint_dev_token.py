#!/usr/bin/env python3
"""Dev OIDC token minter — RSA keypair + JWKS + JWT for local development.

Generates an RSA keypair once (backend/keys/dev_private.pem +
dev_jwks.json, both gitignored), then mints signed JWTs matching the
app's OIDC validation (iss/aud/sub/tenant_id/role claims).

Usage:
    python scripts/mint_dev_token.py --init
    python scripts/mint_dev_token.py --tenant <uuid> --role clinician
    python scripts/mint_dev_token.py --tenant <uuid> --role admin --serve-jwks

Then set in .env:
    OIDC_ISSUER=http://localhost:8901
    OIDC_JWKS_URL=http://localhost:8901/dev_jwks.json
    OIDC_AUDIENCE=clinical-risk-api
    DEV_STATIC_TOKEN=            # leave empty — real JWT path is exercised
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

KEYS_DIR = Path(__file__).resolve().parent.parent / "backend" / "keys"
PRIVATE_KEY = KEYS_DIR / "dev_private.pem"
JWKS_FILE = KEYS_DIR / "dev_jwks.json"

ISSUER = "http://localhost:8901"
AUDIENCE = "clinical-risk-api"
KID = "dev-key-1"


def init_keys() -> None:
    KEYS_DIR.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    PRIVATE_KEY.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    numbers = key.public_key().public_numbers()
    def _b64url(n: int, length: int) -> str:
        import base64

        raw = n.to_bytes(length, "big")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    jwks = {
        "keys": [
            {
                "kty": "RSA",
                "kid": KID,
                "use": "sig",
                "alg": "RS256",
                "n": _b64url(numbers.n, 256),
                "e": _b64url(numbers.e, 3),
            }
        ]
    }
    JWKS_FILE.write_text(json.dumps(jwks, indent=2))
    print(f"Keys written to {KEYS_DIR} (gitignored — dev only)")


def mint(tenant: str, role: str, sub: str | None, ttl: int) -> str:
    if not PRIVATE_KEY.exists():
        sys.exit("Run --init first to generate the dev keypair.")
    key = serialization.load_pem_private_key(PRIVATE_KEY.read_bytes(), password=None)
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": sub or f"dev-{role}-{uuid.uuid4().hex[:8]}",
        "tenant_id": tenant,
        "role": role,
        "attributes": {"department": "icu", "clearance": "clinical"},
        "mfa_verified": role in {"clinician", "admin"},
        "iat": now,
        "exp": now + ttl,
    }
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": KID})


def serve_jwks() -> None:
    """Serve dev_jwks.json over HTTP so the API can fetch JWKS locally."""
    import http.server
    import functools

    handler = functools.partial(
        http.server.SimpleHTTPRequestHandler, directory=str(KEYS_DIR)
    )
    print(f"Serving JWKS at http://localhost:8901/{JWKS_FILE.name}")
    http.server.HTTPServer(("127.0.0.1", 8901), handler).serve_forever()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--init", action="store_true", help="generate dev RSA keypair + JWKS")
    p.add_argument("--tenant", default="00000000-0000-0000-0000-000000000001")
    p.add_argument("--role", default="clinician", choices=["admin", "clinician", "auditor", "viewer", "integration", "breakglass"])
    p.add_argument("--sub", default=None)
    p.add_argument("--ttl", type=int, default=3600)
    p.add_argument("--serve-jwks", action="store_true", help="serve JWKS over HTTP (blocks)")
    args = p.parse_args()

    if args.init:
        init_keys()
    if args.serve_jwks:
        if not JWKS_FILE.exists():
            init_keys()
        serve_jwks()
        return
    print(mint(args.tenant, args.role, args.sub, args.ttl))


if __name__ == "__main__":
    main()
