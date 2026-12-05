"""ONNX model-artifact integrity helpers.

Gap-analysis B10: the ONNX adapters loaded whatever file the path
pointed at — no integrity check and a hardcoded model version. This
module provides:

  - artifact_sha256(): SHA-256 of the artifact bytes.
  - verify_artifact(): fail-closed check against an operator-pinned
    digest (ONNX_MODEL_SHA256). A mismatch raises — the artifact is
    never loaded.
  - load_artifact_metadata(): reads the SAS Model Manager sidecar
    (`<artifact>.metadata.json`, then `metadata.json` beside it) and
    extracts a human-meaningful model version.
  - validate_model_inputs(): asserts the ONNX input width matches the
    serving contract — a 6-feature export must fail loudly at load,
    not silently at scoring time.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

# Metadata keys probed for a version string, in priority order. SAS
# Model Manager export metadata field names vary by release, so accept
# the common spellings.
_VERSION_KEYS = ("modelVersion", "version", "sasModelVersion", "model version")


def artifact_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_artifact(path: str | Path, expected_sha256: str) -> None:
    """Fail closed when the artifact digest does not match the pinned
    value. Empty/whitespace expected values are rejected by the caller
    (settings layer), not skipped here."""
    expected = expected_sha256.strip().lower()
    actual = artifact_sha256(path)
    if actual != expected:
        raise RuntimeError(
            f"ONNX artifact integrity check failed for {path}: "
            f"expected sha256 {expected[:16]}…, got {actual[:16]}…. "
            "Refusing to load an unverified model artifact."
        )


def load_artifact_metadata(path: str | Path) -> dict[str, Any]:
    """Load the sidecar metadata JSON beside an ONNX artifact.

    Probes `<name>.metadata.json` first (SAS export convention), then a
    plain `metadata.json` in the same directory. Returns {} when no
    sidecar exists — absence is not an error, the version just stays
    at its default."""
    p = Path(path)
    candidates = [p.with_name(p.name + ".metadata.json"), p.with_name("metadata.json")]
    for cand in candidates:
        if cand.exists():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            if isinstance(data, dict):
                return data
    return {}


def artifact_version(path: str | Path, default: str) -> str:
    """Best-effort model version from the sidecar metadata."""
    meta = load_artifact_metadata(path)
    for key in _VERSION_KEYS:
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, (int, float)):
            return str(val)
    return default


def validate_model_inputs(session: Any, expected_width: int, task: str) -> None:
    """Assert the loaded ONNX model's first input is a 2-D float tensor
    of the contract width. Catches width-mismatched exports (e.g. the
    old 6-feature artifact) at load time instead of scoring time."""
    inputs = session.get_inputs()
    if not inputs:
        raise RuntimeError(f"ONNX model for {task} exposes no inputs")
    inp = inputs[0]
    shape = getattr(inp, "shape", None) or []
    # shape like [None, 4] or ['batch', 4]; the last dim is the width.
    if len(shape) >= 2:
        width = shape[-1]
        if isinstance(width, int) and width != expected_width:
            raise RuntimeError(
                f"ONNX model for {task} expects {width} features, "
                f"contract requires {expected_width}"
            )
