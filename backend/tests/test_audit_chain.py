from datetime import datetime, timezone

from app.security.audit import GENESIS_HASH, chain_hash, canonical_hash


def test_canonical_hash_stable():
    a = canonical_hash({"b": 1, "a": 2})
    b = canonical_hash({"a": 2, "b": 1})
    assert a == b
    assert len(a) == 64


def test_chain_hash_deterministic():
    ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    h1 = chain_hash(GENESIS_HASH, "abc", ts)
    h2 = chain_hash(GENESIS_HASH, "abc", ts)
    assert h1 == h2
    assert h1 != GENESIS_HASH


def test_chain_detects_payload_tamper():
    ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    original = chain_hash(GENESIS_HASH, canonical_hash({"score": 0.5}), ts)
    tampered = chain_hash(GENESIS_HASH, canonical_hash({"score": 0.9}), ts)
    assert original != tampered
