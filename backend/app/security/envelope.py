"""Work-envelope signing — Redis→worker authentication.

Every stream event carries an HMAC-SHA256 signature over its canonical
payload. The worker verifies before processing; unsigned or forged
events go straight to the DLQ. Redis credentials alone can no longer
induce scoring/audit writes — a writer needs the envelope secret too.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any


def canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()


def sign_envelope(secret: str, payload: dict[str, Any]) -> dict[str, Any]:
    sig = hmac.new(secret.encode(), canonical(payload), hashlib.sha256).hexdigest()
    return {"payload": payload, "sig": sig}


def verify_envelope(secret: str, envelope: dict[str, Any]) -> bool:
    payload = envelope.get("payload")
    sig = envelope.get("sig")
    if not isinstance(payload, dict) or not isinstance(sig, str):
        return False
    expected = hmac.new(secret.encode(), canonical(payload), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)
