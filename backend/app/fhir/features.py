"""FHIR Observation → vitals feature vector extraction.

Maps common LOINC codes to the feature names the scoring models expect.
Latest-value-wins is enforced by clinical time (`effectiveDateTime` /
`effectivePeriod.start`), not list order.
"""

from __future__ import annotations

from datetime import datetime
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


def _clinical_time(resource: dict[str, Any]) -> datetime:
    """Best-effort clinical timestamp; naive/unparseable → datetime.min."""
    effective = resource.get("effectiveDateTime")
    if isinstance(effective, str):
        try:
            return datetime.fromisoformat(effective.replace("Z", "+00:00"))
        except ValueError:
            pass
    period = resource.get("effectivePeriod")
    if isinstance(period, dict) and isinstance(period.get("start"), str):
        try:
            return datetime.fromisoformat(period["start"].replace("Z", "+00:00"))
        except ValueError:
            pass
    issued = resource.get("issued")
    if isinstance(issued, str):
        try:
            return datetime.fromisoformat(issued.replace("Z", "+00:00"))
        except ValueError:
            pass
    return datetime.min


def observation_to_feature(resource: dict[str, Any]) -> tuple[str, float, datetime] | None:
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
        return LOINC_MAP[code], float(value["value"]), _clinical_time(resource)
    except (TypeError, ValueError):
        return None


def build_feature_vector(observations: list[dict[str, Any]]) -> dict[str, float]:
    """Latest-by-clinical-time feature vector across observations."""
    latest: dict[str, tuple[datetime, float]] = {}
    for obs in observations:
        extracted = observation_to_feature(obs)
        if extracted is None:
            continue
        name, value, ts = extracted
        if name not in latest or ts > latest[name][0]:
            latest[name] = (ts, value)
    return {name: value for name, (_, value) in latest.items()}
