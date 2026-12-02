from app.security import tokenizer


def test_patient_token_stable_and_tenant_scoped():
    t1 = tokenizer.patient_token("tenant-a", "Patient/123", "secret")
    t2 = tokenizer.patient_token("tenant-a", "Patient/123", "secret")
    t3 = tokenizer.patient_token("tenant-b", "Patient/123", "secret")
    assert t1 == t2
    assert t1 != t3
    assert t1.startswith("pt-")


def test_token_validation():
    assert tokenizer.is_valid_token(tokenizer.patient_token("t", "p", "s"))
    assert not tokenizer.is_valid_token("bad token!!")
