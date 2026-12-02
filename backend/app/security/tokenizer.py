"""PHI tokenization.

Patient identity is replaced by a deterministic, tenant-scoped token before
any analytics processing. The token→identity mapping lives only in the
encrypted phi_vault (PHI plane). Analytics and CAS see tokens only.
"""

from __future__ import annotations

import hashlib
import hmac
import re

_TOKEN_RE = re.compile(r"^[A-Za-z0-9\-]{8,128}$")


def patient_token(tenant_id: str, patient_fhir_id: str, secret: str) -> str:
    """HMAC-derived stable token — no reversible mapping without the vault."""
    msg = f"{tenant_id}:{patient_fhir_id}".encode()
    return "pt-" + hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()[:32]


def is_valid_token(token: str) -> bool:
    return bool(_TOKEN_RE.match(token))


def extract_name_token(name: dict | None) -> str | None:
    """Pull a display/given+family string out of a FHIR HumanName."""
    if not isinstance(name, dict):
        return None
    if isinstance(name.get("text"), str):
        return name["text"]
    given = " ".join(name.get("given", [])) if isinstance(name.get("given"), list) else ""
    family = name.get("family", "")
    full = f"{given} {family}".strip()
    return full or None
