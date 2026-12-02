from app.config import Settings
from app.security import kms as kms_mod


def _settings(**kw):
    base = dict(kms_provider="local", app_env="development")
    base.update(kw)
    return Settings(**base)


def test_key_ring_rotation_roundtrip():
    s = _settings(
        local_kek="2:new-key-material-32-bytes-padding!",
        local_kek_ring="1:old-key-material-32-bytes-padding!!",
    )
    kms = kms_mod.get_kms(s)
    assert kms.current_kek_version == 2
    envelope, version = kms_mod.encrypt_payload(kms, b"PHI")
    assert version == 2
    assert kms_mod.decrypt_payload(kms, envelope) == b"PHI"


def test_old_version_still_decryptable():
    old = kms_mod.LocalKms(keys={1: b"old-key-material-32-bytes-padding!!"[:32].ljust(32, b"0")})
    envelope, v = kms_mod.encrypt_payload(old, b"legacy")
    assert v == 1
    # Ring retains v1 key alongside new v2 current.
    s = _settings(
        local_kek="2:new-key-material-32-bytes-padding!",
        local_kek_ring="1:old-key-material-32-bytes-padding!!",
    )
    kms = kms_mod.get_kms(s)
    assert kms_mod.decrypt_payload(kms, envelope) == b"legacy"


def test_missing_kek_version_fails():
    s = _settings(local_kek="2:new-key-material-32-bytes-padding!")
    kms = kms_mod.get_kms(s)
    import pytest

    with pytest.raises(RuntimeError, match="KEK version"):
        kms.decrypt_data_key(b"whatever", 99)


def test_production_still_rejects_local():
    import pytest

    s = _settings(app_env="production")
    with pytest.raises(RuntimeError):
        kms_mod.get_kms(s)
