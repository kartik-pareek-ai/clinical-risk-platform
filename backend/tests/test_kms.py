from app.security import kms as kms_mod
from app.config import Settings


def test_local_kms_roundtrip():
    settings = Settings(kms_provider="local", local_kek="test-key-32-bytes-padding-xx!!")
    kms = kms_mod.get_kms(settings)
    envelope, version = kms_mod.encrypt_payload(kms, b'{"patient":"secret"}')
    assert version == 1
    assert kms_mod.decrypt_payload(kms, envelope) == b'{"patient":"secret"}'


def test_envelope_is_not_plaintext():
    settings = Settings(kms_provider="local", local_kek="test-key-32-bytes-padding-xx!!")
    kms = kms_mod.get_kms(settings)
    envelope, _ = kms_mod.encrypt_payload(kms, b"PHI-DATA")
    assert b"PHI-DATA" not in envelope


def test_production_rejects_local_kms():
    import pytest

    settings = Settings(app_env="production", kms_provider="local")
    with pytest.raises(RuntimeError):
        kms_mod.get_kms(settings)
