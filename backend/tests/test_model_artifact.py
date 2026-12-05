import hashlib
import json

import pytest

from app.config import Settings
from app.sas.model_artifact import (
    artifact_sha256,
    artifact_version,
    load_artifact_metadata,
    validate_model_inputs,
    verify_artifact,
)
from app.sas.onnx_runtime import OnnxScoringAdapter


def _write(tmp_path, name="model.onnx", content=b"onnx-bytes"):
    p = tmp_path / name
    p.write_bytes(content)
    return p


def test_artifact_sha256_matches_hashlib(tmp_path):
    p = _write(tmp_path)
    assert artifact_sha256(p) == hashlib.sha256(b"onnx-bytes").hexdigest()


def test_verify_artifact_accepts_matching_digest(tmp_path):
    p = _write(tmp_path)
    digest = artifact_sha256(p)
    verify_artifact(p, digest)  # no raise
    verify_artifact(p, digest.upper())  # case-insensitive


def test_verify_artifact_rejects_mismatch(tmp_path):
    p = _write(tmp_path)
    with pytest.raises(RuntimeError, match="integrity check failed"):
        verify_artifact(p, "0" * 64)


def test_artifact_version_prefers_named_sidecar(tmp_path):
    p = _write(tmp_path)
    (tmp_path / "model.onnx.metadata.json").write_text(
        json.dumps({"modelVersion": "2.3.4"}), encoding="utf-8"
    )
    assert artifact_version(p, "0.0.0") == "2.3.4"


def test_artifact_version_falls_back_to_plain_sidecar(tmp_path):
    p = _write(tmp_path)
    (tmp_path / "metadata.json").write_text(
        json.dumps({"version": "1.2.0"}), encoding="utf-8"
    )
    assert artifact_version(p, "0.0.0") == "1.2.0"


def test_artifact_version_default_when_no_sidecar(tmp_path):
    p = _write(tmp_path)
    assert artifact_version(p, "0.0.0") == "0.0.0"
    assert load_artifact_metadata(p) == {}


def test_load_artifact_metadata_ignores_malformed(tmp_path):
    p = _write(tmp_path)
    (tmp_path / "model.onnx.metadata.json").write_text("{not json", encoding="utf-8")
    assert load_artifact_metadata(p) == {}


class _FakeInput:
    def __init__(self, shape, type_="tensor(float)"):
        self.shape = shape
        self.type = type_


class _FakeSession:
    def __init__(self, shape, type_="tensor(float)"):
        self._inputs = [_FakeInput(shape, type_)]

    def get_inputs(self):
        return self._inputs


def test_validate_model_inputs_accepts_contract_width():
    validate_model_inputs(_FakeSession([None, 4]), expected_width=4, task="t")
    validate_model_inputs(_FakeSession(["batch", 4]), expected_width=4, task="t")


def test_validate_model_inputs_rejects_wrong_width():
    with pytest.raises(RuntimeError, match="expects 6 features"):
        validate_model_inputs(_FakeSession([None, 6]), expected_width=4, task="t")


def test_validate_model_inputs_rejects_wrong_dtype():
    with pytest.raises(RuntimeError, match="tensor\\(float\\)"):
        validate_model_inputs(
            _FakeSession([None, 4], type_="tensor(double)"),
            expected_width=4, task="t",
        )


def test_validate_model_inputs_rejects_wrong_rank():
    for shape in ([4], [None, 1, 4]):
        with pytest.raises(RuntimeError, match="rank is"):
            validate_model_inputs(_FakeSession(shape), expected_width=4, task="t")


def test_onnx_adapter_refuses_mismatched_artifact(tmp_path):
    """A pinned digest that doesn't match must fail closed before
    onnxruntime is even imported."""
    p = _write(tmp_path)
    adapter = OnnxScoringAdapter(
        Settings(onnx_sepsis_model_path=str(p), onnx_model_sha256="0" * 64)
    )
    assert adapter.available
    with pytest.raises(RuntimeError, match="integrity check failed"):
        adapter._load()
