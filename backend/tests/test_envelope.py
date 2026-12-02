

from app.security.envelope import sign_envelope, verify_envelope


def test_sign_verify_roundtrip():
    env = sign_envelope("s3cret", {"a": 1, "b": [1, 2]})
    assert verify_envelope("s3cret", env)


def test_tampered_payload_rejected():
    env = sign_envelope("s3cret", {"score": 0.1})
    env["payload"]["score"] = 0.99
    assert not verify_envelope("s3cret", env)


def test_wrong_secret_rejected():
    env = sign_envelope("s3cret", {"a": 1})
    assert not verify_envelope("other", env)


def test_missing_fields_rejected():
    assert not verify_envelope("s3cret", {})
    assert not verify_envelope("s3cret", {"payload": {}})


def test_key_order_irrelevant():
    env = sign_envelope("s3cret", {"a": 1, "b": 2})
    env["payload"] = {"b": 2, "a": 1}
    assert verify_envelope("s3cret", env)
