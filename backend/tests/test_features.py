from app.fhir.features import build_feature_vector, observation_to_feature


def obs(oid, loinc, value, effective):
    return {
        "resourceType": "Observation",
        "id": oid,
        "status": "final",
        "code": {"coding": [{"system": "http://loinc.org", "code": loinc}]},
        "effectiveDateTime": effective,
        "valueQuantity": {"value": value, "unit": "x"},
    }


def test_latest_by_clinical_time_not_list_order():
    newer = obs("o1", "8867-4", 120.0, "2026-01-02T10:00:00Z")
    older = obs("o2", "8867-4", 80.0, "2026-01-01T10:00:00Z")
    # Older listed last — must NOT win.
    features = build_feature_vector([newer, older])
    assert features["heart_rate"] == 120.0


def test_mixed_naive_and_aware_timestamps_do_not_crash():
    aware = obs("o1", "8867-4", 120.0, "2026-01-02T10:00:00Z")
    naive = obs("o2", "8867-4", 80.0, "2026-01-01T10:00:00")  # no tz suffix
    undated = {"resourceType": "Observation", "id": "o3",
               "code": {"coding": [{"code": "8867-4"}]},
               "valueQuantity": {"value": 70.0}}
    features = build_feature_vector([aware, naive, undated])
    assert features["heart_rate"] == 120.0


def test_unknown_loinc_ignored():
    o = obs("o1", "99999-9", 5.0, "2026-01-01T00:00:00Z")
    assert build_feature_vector([o]) == {}


def test_missing_value_quantity_ignored():
    o = {"resourceType": "Observation", "id": "o1",
         "code": {"coding": [{"code": "8867-4"}]}}
    assert observation_to_feature(o) is None


def test_malformed_coding_and_nonfinite_vital_do_not_reach_scorer():
    invalid_code = obs("o1", ["8867-4"], 90, "2026-01-01T00:00:00Z")
    infinite = obs("o2", "59408-5", "inf", "2026-01-01T00:00:00Z")
    assert build_feature_vector([invalid_code, infinite]) == {}
