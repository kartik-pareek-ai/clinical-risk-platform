"""FHIR Observation → vitals feature vector extraction.

Maps common LOINC codes to the feature names the scoring models expect.
Latest-value-wins is enforced by clinical time (`effectiveDateTime` /
`effectivePeriod.start`), not list order.
"""

from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite
from typing import Any

LOINC_MAP = {
    "8867-4": "heart_rate",        # Heart rate
    "9279-1": "respiratory_rate",  # Respiratory rate
    "8480-6": "systolic_bp",       # Systolic BP
    "8310-5": "temperature",       # Body temperature
    "59408-5": "spo2",             # SpO2 (pulse oximetry)
    "2708-6": "spo2",              # O2 saturation, arterial blood
    "6690-2": "wbc",               # WBC count
    "718-7": "hemoglobin",
    "2160-0": "creatinine",
}


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _clinical_time(resource: dict[str, Any]) -> datetime:
    """Best-effort clinical timestamp; unparseable/missing → aware datetime.min."""
    for candidate in (
        resource.get("effectiveDateTime"),
        (resource.get("effectivePeriod") or {}).get("start")
        if isinstance(resource.get("effectivePeriod"), dict)
        else None,
        resource.get("issued"),
    ):
        ts = _parse_ts(candidate)
        if ts is not None:
            return ts
    return datetime.min.replace(tzinfo=timezone.utc)


def observation_to_feature(resource: dict[str, Any]) -> tuple[str, float, datetime] | None:
    concept = resource.get("code")
    codings = concept.get("coding") if isinstance(concept, dict) else None
    if not isinstance(codings, list):
        return None
    code = None
    for coding in codings:
        value = coding.get("code") if isinstance(coding, dict) else None
        if isinstance(value, str) and value in LOINC_MAP:
            code = value
            break
    if code is None:
        return None
    value = resource.get("valueQuantity")
    if not isinstance(value, dict) or "value" not in value or isinstance(value["value"], bool):
        return None
    try:
        number = float(value["value"])
    except (TypeError, ValueError, OverflowError):
        return None
    if not isfinite(number):
        return None
    name = LOINC_MAP[code]
    if name == "temperature":
        # Models are trained on Celsius. The UCUM `code` is authoritative;
        # the free-text `unit` label is only a fallback hint. Unknown
        # machine-readable codes are refused rather than scored as Celsius.
        unit_code = value.get("code")
        unit_label = value.get("unit")
        label = unit_label.strip().lower() if isinstance(unit_label, str) else ""
        is_fahrenheit = unit_code in ("[degF]", "degF") or (
            not unit_code and label in ("[degf]", "degf", "fahrenheit", "°f")
        )
        if is_fahrenheit:
            number = (number - 32.0) * (5.0 / 9.0)
        elif unit_code and unit_code not in ("Cel", "[degC]"):
            return None
    return name, number, _clinical_time(resource)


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
