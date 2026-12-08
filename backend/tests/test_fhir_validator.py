import pytest

from app.fhir.validator import (
    FhirValidationError,
    validate_bundle,
)


def make_bundle(resources):
    return {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": r} for r in resources]}


def patient(pid="p1"):
    return {"resourceType": "Patient", "id": pid, "name": [{"text": "Test Patient"}]}


def observation(oid="o1", loinc="8867-4", value=110.0, subj="Patient/p1"):
    return {
        "resourceType": "Observation",
        "id": oid,
        "status": "final",
        "code": {"coding": [{"system": "http://loinc.org", "code": loinc}]},
        "subject": {"reference": subj},
        "valueQuantity": {"value": value, "unit": "bpm"},
    }


def test_valid_bundle():
    out = validate_bundle(make_bundle([patient(), observation()]))
    assert len(out) == 2
    obs = next(r for r in out if r.resource_type == "Observation")
    assert obs.patient_ref == "p1"
    assert len(obs.resource_hash) == 64


def test_rejects_non_bundle():
    with pytest.raises(FhirValidationError):
        validate_bundle({"resourceType": "Patient", "id": "x"})


def test_rejects_unsupported_resource():
    bad = {"resourceType": "Binary", "id": "b1"}
    with pytest.raises(FhirValidationError, match="unsupported"):
        validate_bundle(make_bundle([bad]))


def test_rejects_missing_id():
    bad = {"resourceType": "Patient"}
    with pytest.raises(FhirValidationError, match="id required"):
        validate_bundle(make_bundle([bad]))


def test_intra_bundle_duplicates_deduped():
    out = validate_bundle(make_bundle([patient("p1"), patient("p1")]))
    assert len(out) == 1


def test_non_string_resource_type_rejected():
    bad = {"resourceType": ["Patient"], "id": "x"}
    with pytest.raises(FhirValidationError):
        validate_bundle(make_bundle([bad]))


def test_patient_self_reference():
    out = validate_bundle(make_bundle([patient("p9")]))
    assert out[0].patient_ref == "p9"


def test_medication_statement_is_linked_to_patient():
    [statement] = validate_bundle(make_bundle([{
        "resourceType": "MedicationStatement",
        "id": "ms1",
        "subject": {"reference": "Patient/p1"},
    }]))
    assert statement.patient_ref == "p1"
