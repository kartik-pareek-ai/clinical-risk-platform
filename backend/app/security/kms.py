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


class AwsKms:
    """AWS KMS provider — GenerateDataKey/Decrypt envelope wrapping."""

    def __init__(self, key_id: str, region: str):
        import boto3  # imported lazily; boto3 is a prod dependency

        self._client = boto3.client("kms", region_name=region)
        self._key_id = key_id

    def generate_data_key(self) -> tuple[bytes, bytes]:
        resp = self._client.generate_data_key(KeyId=self._key_id, KeySpec="AES_256")
        return resp["Plaintext"], resp["CiphertextBlob"]

    def decrypt_data_key(self, wrapped: bytes) -> bytes:
        return self._client.decrypt(CiphertextBlob=wrapped)["Plaintext"]


class AzureKeyVaultKms:
    """Azure Key Vault provider — RSA-OAEP-256 wrap/unwrap of AES-256 DEKs.

    The wrapped-DEK blob embeds the key version identifier so key rotation
    never strands existing ciphertext: [2-byte key_id len][key_id][wrapped DEK].
    """

    def __init__(self, vault_url: str, key_name: str):
        from azure.identity import DefaultAzureCredential
        from azure.keyvault.keys.crypto import KeyWrapAlgorithm

        self._cred = DefaultAzureCredential()
        self._vault_url = vault_url.rstrip("/")
        self._key_name = key_name
        self._wrap_algo = KeyWrapAlgorithm.rsa_oaep_256
        self._client = self._crypto_client(f"{self._vault_url}/keys/{key_name}")

    def _crypto_client(self, key_id: str):
        from azure.keyvault.keys.crypto import CryptographyClient

        return CryptographyClient(key_id, credential=self._cred)

    def generate_data_key(self) -> tuple[bytes, bytes]:
        dek = AESGCM.generate_key(bit_length=256)
        result = self._client.wrap_key(self._wrap_algo, dek)
        key_id = (result.key_id or "").encode()
        return dek, len(key_id).to_bytes(2, "big") + key_id + result.encrypted_key

    def decrypt_data_key(self, wrapped: bytes) -> bytes:
        klen = int.from_bytes(wrapped[:2], "big")
        key_id = wrapped[2 : 2 + klen].decode()
        ciphertext = wrapped[2 + klen :]
        client = self._crypto_client(key_id) if key_id else self._client
        return client.unwrap_key(self._wrap_algo, ciphertext).key


def _load_local_kek(settings: Settings) -> bytes:
    raw = settings.local_kek or "dev-only-32-byte-master-key-change-me!!"
    key = raw.encode()[:32].ljust(32, b"0")
    if settings.is_production:
        raise RuntimeError("LOCAL KMS provider is not permitted outside development")
    return key


def get_kms(settings: Settings) -> KmsProvider:
    if settings.kms_provider == "aws":
        if not (settings.aws_kms_key_id and settings.aws_region):
            raise RuntimeError("AWS_KMS_KEY_ID and AWS_REGION are required")
        return AwsKms(settings.aws_kms_key_id, settings.aws_region)
    if settings.kms_provider == "azure":
        if not settings.azure_key_vault_url:
            raise RuntimeError("AZURE_KEY_VAULT_URL is required")
        return AzureKeyVaultKms(settings.azure_key_vault_url, settings.azure_kek_key_name)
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
