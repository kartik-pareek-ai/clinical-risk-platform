"""FHIR Observation → vitals feature vector extraction.

Maps common LOINC codes to the feature names the scoring models expect.
Unknown codes are ignored; the worker logs coverage for observability.
"""

from __future__ import annotations

from typing import Any

LOINC_MAP = {
    "8867-4": "heart_rate",        # Heart rate
    "9279-1": "respiratory_rate",  # Respiratory rate
    "8480-6": "systolic_bp",       # Systolic BP
    "8310-5": "temperature",       # Body temperature
    "59408-5": "spo2",             # SpO2
    "6690-2": "wbc",               # WBC count
    "718-7": "hemoglobin",
    "2160-0": "creatinine",
}


def observation_to_feature(resource: dict[str, Any]) -> tuple[str, float] | None:
    code = None
    for coding in (resource.get("code", {}) or {}).get("coding", []) or []:
        if isinstance(coding, dict) and coding.get("code") in LOINC_MAP:
            code = coding["code"]
            break
    if code is None:
        return None
    value = resource.get("valueQuantity")
    if not isinstance(value, dict) or "value" not in value:
        return None
    try:
        return LOINC_MAP[code], float(value["value"])
    except (TypeError, ValueError):
        return None


def build_feature_vector(observations: list[dict[str, Any]]) -> dict[str, float]:
    """Latest-value-wins feature vector across a patient's observations."""
    features: dict[str, float] = {}
    for obs in observations:
        extracted = observation_to_feature(obs)
        if extracted:
            features[extracted[0]] = extracted[1]
    return features
