"""Prediction & data drift monitoring for the sepsis hot path.

Compares the vitals and predicted-risk distribution of recent scoring
audit entries against the training reference captured in
models/sepsis_baseline.json (built by models/build_baseline.py).

Per feature we report:
  - PSI (Population Stability Index) over the baseline decile bins —
    the standard credit-risk drift metric: <0.10 stable, 0.10–0.25
    moderate shift, ≥0.25 significant drift.
  - mean z-shift relative to the baseline std.

For predicted risk we track the P_SEPSIS_ONSET1 mean shift and the
alert-rate delta vs the baseline alert rate.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

FEATURES = ("SPO2", "SYSTOLIC_BP", "TEMPERATURE", "WBC")

# PSI thresholds (SAS drift-report convention).
_PSI_STABLE = 0.10
_PSI_MODERATE = 0.25
# Alert-rate delta (absolute) that flags risk-distribution drift.
_ALERT_RATE_DELTA = 0.10
_EPS = 1e-6


def default_baseline_path() -> Path | None:
    """Locate sepsis_baseline.json: env override, container path, then
    the repo checkout layout used in dev/CI."""
    candidates = [
        Path("/models/sepsis_baseline.json"),
        # backend/app/services/drift.py → repo root is parents[3]
        Path(__file__).resolve().parents[3] / "models" / "sepsis_baseline.json",
    ]
    for p in candidates:
        if p.exists():
            return p
    return None


def load_baseline(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else default_baseline_path()
    if p is None or not p.exists():
        raise FileNotFoundError(
            "sepsis baseline not found — run models/build_baseline.py "
            "or set DRIFT_BASELINE_PATH"
        )
    return json.loads(p.read_text(encoding="utf-8"))


def _psi(expected_edges: list[float], expected_counts: list[float],
         actual: list[float]) -> float:
    """PSI of `actual` values binned on the baseline decile edges.

    expected_counts are the baseline per-bin proportions (must sum to 1).
    Both distributions are epsilon-smoothed so empty bins don't explode.
    """
    n_bins = len(expected_counts)
    actual_counts = [0.0] * n_bins
    for v in actual:
        idx = _bin_index(expected_edges, v)
        actual_counts[idx] += 1.0
    n = max(len(actual), 1)
    psi = 0.0
    for e, a in zip(expected_counts, actual_counts):
        e_frac = max(e, _EPS)
        a_frac = max(a / n, _EPS)
        psi += (a_frac - e_frac) * math.log(a_frac / e_frac)
    return psi


def _bin_index(edges: list[float], v: float) -> int:
    """Decile edges are interior quantiles → len(edges)+1 bins.

    Half-open bins [edge_i, edge_i+1) matching np.histogram: a value
    equal to an edge belongs to the UPPER bin."""
    lo, hi = 0, len(edges)
    while lo < hi:
        mid = (lo + hi) // 2
        if v < edges[mid]:
            hi = mid
        else:
            lo = mid + 1
    return lo


def _baseline_bin_probs(feature_stats: dict[str, Any]) -> list[float]:
    """Expected per-bin proportions stored by build_baseline.py. Falls
    back to uniform over the decile bins for older baselines."""
    probs = feature_stats.get("decile_probs")
    if isinstance(probs, list) and probs:
        return [float(p) for p in probs]
    n_bins = len(feature_stats.get("decile_edges", [])) + 1
    return [1.0 / n_bins] * max(n_bins, 1)


def _feature_drift(entries: list[dict[str, Any]], name: str,
                   stats: dict[str, Any],
                   min_samples: int) -> dict[str, Any]:
    values = []
    for e in entries:
        vitals = e.get("input_vitals") or {}
        v = vitals.get(name)
        if v is None:
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            values.append(f)

    mean = sum(values) / len(values) if values else 0.0
    edges = stats.get("decile_edges", [])
    expected = _baseline_bin_probs(stats)
    # Under-sampled features report insufficient_data rather than
    # drift from a handful of (or zero) observations.
    if len(values) < min_samples:
        return {
            "feature": name,
            "n": len(values),
            "mean": round(mean, 4) if values else None,
            "baseline_mean": stats.get("mean"),
            "psi": None,
            "z_shift": None,
            "status": "insufficient_data",
        }
    psi = _psi(edges, expected, values)
    std = stats.get("std") or 0.0
    z_shift = abs(mean - (stats.get("mean") or 0.0)) / std if std > 0 else 0.0

    if psi >= _PSI_MODERATE or z_shift >= 3.0:
        status = "drift"
    elif psi >= _PSI_STABLE or z_shift >= 2.0:
        status = "moderate"
    else:
        status = "stable"
    return {
        "feature": name,
        "n": len(values),
        "mean": round(mean, 4),
        "baseline_mean": stats.get("mean"),
        "psi": round(psi, 4),
        "z_shift": round(z_shift, 4),
        "status": status,
    }


def _risk_drift(entries: list[dict[str, Any]],
                baseline: dict[str, Any],
                min_samples: int) -> dict[str, Any]:
    p1_stats = baseline.get("p_sepsis_onset1", {})
    p1_values = []
    for e in entries:
        p1 = e.get("p_sepsis_onset1")
        if p1 is None:
            continue
        try:
            f = float(p1)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            p1_values.append(f)

    # Alert rate is recomputed from stored probabilities at the
    # BASELINE threshold — the stored tier_a_alert flags were set at
    # whatever runtime threshold was configured at scoring time, so
    # counting them would report drift on a pure config change.
    threshold = p1_stats.get("alert_threshold")
    if threshold is None:
        threshold = baseline.get("alert_threshold", 0.5)
    scored = len(p1_values)
    alerts = sum(1 for v in p1_values if v >= threshold)
    base_alert = p1_stats.get("alert_rate")
    alert_rate = alerts / scored if scored else 0.0
    alert_delta = (
        abs(alert_rate - base_alert) if base_alert is not None else 0.0
    )
    mean = sum(p1_values) / len(p1_values) if p1_values else 0.0
    std = p1_stats.get("std") or 0.0
    z_shift = abs(mean - (p1_stats.get("mean") or 0.0)) / std if std > 0 else 0.0

    if scored < min_samples:
        status = "insufficient_data"
    elif alert_delta >= _ALERT_RATE_DELTA or z_shift >= 3.0:
        status = "drift"
    elif alert_delta >= _ALERT_RATE_DELTA / 2 or z_shift >= 2.0:
        status = "moderate"
    else:
        status = "stable"
    return {
        "n": scored,
        "mean_p_sepsis_onset1": round(mean, 6),
        "baseline_mean_p1": p1_stats.get("mean"),
        "z_shift": round(z_shift, 4) if scored >= min_samples else None,
        "alert_rate": round(alert_rate, 4),
        "alert_threshold_used": threshold,
        "baseline_alert_rate": base_alert,
        "alert_rate_delta": round(alert_delta, 4),
        "status": status,
    }


def compute_drift(entries: list[dict[str, Any]],
                  baseline: dict[str, Any],
                  min_samples: int = 30) -> dict[str, Any]:
    """Drift report over the given audit entries (already tenant-scoped
    and windowed by the caller)."""
    n = len(entries)
    if n < min_samples:
        return {
            "status": "insufficient_data",
            "samples": n,
            "min_samples": min_samples,
            "features": {},
            "risk": {},
            "baseline": {
                "generated_at": baseline.get("generated_at"),
                "n_samples": baseline.get("n_samples"),
                "source_csv": baseline.get("source_csv"),
            },
        }

    features = {
        name: _feature_drift(
            entries, name,
            baseline.get("features", {}).get(name, {}),
            min_samples,
        )
        for name in FEATURES
    }
    risk = _risk_drift(entries, baseline, min_samples)

    worst = "stable"
    order = {"stable": 0, "moderate": 1, "drift": 2}
    # insufficient_data slices are reported but never escalate status.
    for d in list(features.values()) + [risk]:
        if order.get(d["status"], 0) > order[worst]:
            worst = d["status"]
    slices = list(features.values()) + [risk]
    if all(d["status"] == "insufficient_data" for d in slices):
        worst = "insufficient_data"

    return {
        "status": worst,
        "samples": n,
        "min_samples": min_samples,
        "features": features,
        "risk": risk,
        "baseline": {
            "generated_at": baseline.get("generated_at"),
            "n_samples": baseline.get("n_samples"),
            "source_csv": baseline.get("source_csv"),
            "onnx_model": baseline.get("onnx_model"),
        },
    }
