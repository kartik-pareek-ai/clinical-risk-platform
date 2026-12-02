"""Key-management abstraction for PHI vault envelope encryption.

Providers: local (dev/test, AES-256-GCM with a versioned KEK ring),
aws (AWS KMS — rotation managed by AWS), azure (Azure Key Vault —
wrapped blob embeds the key version so rotation never strands data).

Envelope layout (single storable blob):
    [1B kek_version][2B wrapped-DEK length][wrapped DEK][12B nonce][AES-256-GCM ct]
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Protocol

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import Settings


class KmsProvider(Protocol):
    current_kek_version: int

    def generate_data_key(self) -> tuple[bytes, bytes, int]: ...
    def decrypt_data_key(self, wrapped: bytes, kek_version: int) -> bytes: ...


def _wrap(kek: bytes, dek: bytes) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(kek).encrypt(nonce, dek, None)


def _unwrap(kek: bytes, wrapped: bytes) -> bytes:
    return AESGCM(kek).decrypt(wrapped[:12], wrapped[12:], None)


@dataclass
class LocalKms:
    """Dev/test provider with a versioned KEK ring.

    keys maps kek_version -> 32-byte key. The highest version is used for
    new wraps; older versions remain decryptable until removed after all
    data is re-wrapped (see scripts/rotate_kek.py).
    """

    keys: dict[int, bytes] = field(default_factory=dict)

    @property
    def current_kek_version(self) -> int:
        return max(self.keys)

    def generate_data_key(self) -> tuple[bytes, bytes, int]:
        version = self.current_kek_version
        dek = AESGCM.generate_key(bit_length=256)
        return dek, _wrap(self.keys[version], dek), version

    def decrypt_data_key(self, wrapped: bytes, kek_version: int) -> bytes:
        kek = self.keys.get(kek_version)
        if kek is None:
            raise RuntimeError(f"KEK version {kek_version} not in local key ring")
        return _unwrap(kek, wrapped)


class AwsKms:
    """AWS KMS provider — GenerateDataKey/Decrypt envelope wrapping.

    AWS KMS key rotation is transparent: the same key id decrypts all
    versions, so kek_version records the key-spec generation for audit.
    """

    def __init__(self, key_id: str, region: str):
        import boto3  # imported lazily; boto3 is a prod dependency

        self._client = boto3.client("kms", region_name=region)
        self._key_id = key_id
        self.current_kek_version = 1

    def generate_data_key(self) -> tuple[bytes, bytes, int]:
        resp = self._client.generate_data_key(KeyId=self._key_id, KeySpec="AES_256")
        return resp["Plaintext"], resp["CiphertextBlob"], self.current_kek_version

    def decrypt_data_key(self, wrapped: bytes, kek_version: int) -> bytes:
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
        self.current_kek_version = 1

    def _crypto_client(self, key_id: str):
        from azure.keyvault.keys.crypto import CryptographyClient

        return CryptographyClient(key_id, credential=self._cred)

    def generate_data_key(self) -> tuple[bytes, bytes, int]:
        dek = AESGCM.generate_key(bit_length=256)
        result = self._client.wrap_key(self._wrap_algo, dek)
        key_id = (result.key_id or "").encode()
        wrapped = len(key_id).to_bytes(2, "big") + key_id + result.encrypted_key
        return dek, wrapped, self.current_kek_version

    def decrypt_data_key(self, wrapped: bytes, kek_version: int) -> bytes:
        klen = int.from_bytes(wrapped[:2], "big")
        key_id = wrapped[2 : 2 + klen].decode()
        ciphertext = wrapped[2 + klen :]
        client = self._crypto_client(key_id) if key_id else self._client
        return client.unwrap_key(self._wrap_algo, ciphertext).key


def _pad_key(raw: str) -> bytes:
    return raw.encode()[:32].ljust(32, b"0")


def _load_local_kms(settings: Settings) -> LocalKms:
    if settings.is_production:
        raise RuntimeError("LOCAL KMS provider is not permitted outside development")
    # Key ring: LOCAL_KEK is the current version; LOCAL_KEK_PREVIOUS holds
    # comma-separated "version:material" pairs retained for decryption.
    keys: dict[int, bytes] = {}
    ring = getattr(settings, "local_kek_ring", "") or ""
    current_ver = 1
    current_mat = settings.local_kek or "dev-only-32-byte-master-key-change-me!!"
    if ":" in current_mat:
        ver, _, mat = current_mat.partition(":")
        current_ver, current_mat = int(ver), mat
    keys[current_ver] = _pad_key(current_mat)
    for pair in ring.split(","):
        pair = pair.strip()
        if not pair:
            continue
        ver, _, mat = pair.partition(":")
        keys[int(ver)] = _pad_key(mat)
    if not keys:
        keys[1] = _pad_key(current_mat)
    return LocalKms(keys=keys)


def get_kms(settings: Settings) -> KmsProvider:
    if settings.kms_provider == "aws":
        if not (settings.aws_kms_key_id and settings.aws_region):
            raise RuntimeError("AWS_KMS_KEY_ID and AWS_REGION are required")
        return AwsKms(settings.aws_kms_key_id, settings.aws_region)
    if settings.kms_provider == "azure":
        if not settings.azure_key_vault_url:
            raise RuntimeError("AZURE_KEY_VAULT_URL is required")
        return AzureKeyVaultKms(settings.azure_key_vault_url, settings.azure_kek_key_name)
    return _load_local_kms(settings)


def encrypt_payload(kms: KmsProvider, plaintext: bytes) -> tuple[bytes, int]:
    """Envelope-encrypt into a single storable blob:
    [1B kek_version][2B wrapped-DEK length][wrapped DEK][12B nonce][ct].
    Returns (envelope, kek_version).
    """
    dek, wrapped, version = kms.generate_data_key()
    nonce = os.urandom(12)
    ct = AESGCM(dek).encrypt(nonce, plaintext, None)
    envelope = (
        bytes([version & 0xFF])
        + len(wrapped).to_bytes(2, "big")
        + wrapped
        + nonce
        + ct
    )
    return envelope, version


def decrypt_payload(kms: KmsProvider, envelope: bytes) -> bytes:
    version = envelope[0]
    wlen = int.from_bytes(envelope[1:3], "big")
    wrapped = envelope[3 : 3 + wlen]
    rest = envelope[3 + wlen :]
    dek = kms.decrypt_data_key(wrapped, version)
    return AESGCM(dek).decrypt(rest[:12], rest[12:], None)
