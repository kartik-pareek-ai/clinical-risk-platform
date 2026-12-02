"""Key-management abstraction for PHI vault envelope encryption.

Providers: local (dev, AES-256-GCM with a local KEK), aws (KMS), azure
(Key Vault). Production deployments inject real providers; the interface
keeps application code provider-agnostic.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Protocol

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import Settings


class KmsProvider(Protocol):
    def generate_data_key(self) -> tuple[bytes, bytes]: ...
    def decrypt_data_key(self, wrapped: bytes) -> bytes: ...


@dataclass(frozen=True)
class LocalKms:
    """Dev-only provider. Wraps DEKs with a local master key (NOT for prod)."""

    master_key: bytes

    def generate_data_key(self) -> tuple[bytes, bytes]:
        dek = AESGCM.generate_key(bit_length=256)
        return dek, _wrap(self.master_key, dek)

    def decrypt_data_key(self, wrapped: bytes) -> bytes:
        return _unwrap(self.master_key, wrapped)


def _wrap(kek: bytes, dek: bytes) -> bytes:
    nonce = os.urandom(12)
    ct = AESGCM(kek).encrypt(nonce, dek, None)
    return nonce + ct


def _unwrap(kek: bytes, wrapped: bytes) -> bytes:
    return AESGCM(kek).decrypt(wrapped[:12], wrapped[12:], None)


def _load_local_kek(settings: Settings) -> bytes:
    raw = settings.local_kek or "dev-only-32-byte-master-key-change-me!!"
    key = raw.encode()[:32].ljust(32, b"0")
    if settings.app_env == "production":
        raise RuntimeError("LOCAL KMS provider is not permitted in production")
    return key


def get_kms(settings: Settings) -> KmsProvider:
    if settings.kms_provider == "aws":
        raise NotImplementedError("AWS KMS provider lands in Phase 1 (boto3)")
    if settings.kms_provider == "azure":
        raise NotImplementedError("Azure Key Vault provider lands in Phase 1")
    return LocalKms(master_key=_load_local_kek(settings))


def encrypt_payload(kms: KmsProvider, plaintext: bytes) -> tuple[bytes, int]:
    """Envelope-encrypt into a single storable blob:
    [2-byte wrapped-DEK length][wrapped DEK][12-byte nonce][AES-256-GCM ciphertext].
    Returns (envelope, kek_version).
    """
    dek, wrapped = kms.generate_data_key()
    nonce = os.urandom(12)
    ct = AESGCM(dek).encrypt(nonce, plaintext, None)
    envelope = len(wrapped).to_bytes(2, "big") + wrapped + nonce + ct
    return envelope, 1


def decrypt_payload(kms: KmsProvider, envelope: bytes) -> bytes:
    wlen = int.from_bytes(envelope[:2], "big")
    wrapped, rest = envelope[2 : 2 + wlen], envelope[2 + wlen :]
    dek = kms.decrypt_data_key(wrapped)
    return AESGCM(dek).decrypt(rest[:12], rest[12:], None)
