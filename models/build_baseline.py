"""Build models/sepsis_baseline.json — the reference distributions that
GET /api/v1/drift/sepsis compares live scoring traffic against.

Reads models/sepsis_features.csv (the same training extract used by
export_onnx.py), scores every row through models/sepsis_tier_a.onnx,
and records per-feature decile edges plus P(SEPSIS_ONSET=1) statistics
and the alert rate at the configured threshold.

Run from the repo root with the backend venv:
    backend/.venv/Scripts/python models/build_baseline.py   # Windows
    backend/.venv/bin/python models/build_baseline.py       # Linux/macOS
"""

from __future__ import annotations

import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
CSV_PATH = ROOT / "sepsis_features.csv"
ONNX_PATH = ROOT / "sepsis_tier_a.onnx"
OUT_PATH = ROOT / "sepsis_baseline.json"
ALERT_THRESHOLD = 0.5

# dmcas_scoreinputs.json contract order — must match the ONNX input.
FEATURES = ["SPO2", "SYSTOLIC_BP", "TEMPERATURE", "WBC"]


def _decile_edges(values: np.ndarray) -> list[float]:
    """9 interior quantile edges → 10 equal-frequency bins for PSI."""
    qs = np.linspace(0.1, 0.9, 9)
    edges = np.quantile(values, qs)
    # Dedupe while preserving order — constant/near-constant features
    # collapse to fewer bins rather than producing zero-width edges.
    out: list[float] = []
    for e in edges:
        e = float(e)
        if not out or e > out[-1]:
            out.append(e)
    return out


def _stats(values: np.ndarray) -> dict:
    edges = _decile_edges(values)
    # Actual per-bin proportions on those edges — PSI compares observed
    # vs expected bin shares, so store the real histogram, not an
    # assumption of uniformity (deduped edges break equal-frequency).
    if edges:
        counts, _ = np.histogram(values, bins=[-np.inf, *edges, np.inf])
        probs = counts / counts.sum()
    else:
        probs = np.array([1.0])
    return {
        "n": int(values.size),
        "mean": float(values.mean()),
        "std": float(values.std()),
        "min": float(values.min()),
        "max": float(values.max()),
        "decile_edges": edges,
        "decile_probs": [float(p) for p in probs],
    }


def main() -> int:
    if not CSV_PATH.exists():
        print(f"missing {CSV_PATH} — place sepsis_features.csv in models/", file=sys.stderr)
        return 1
    if not ONNX_PATH.exists():
        print(f"missing {ONNX_PATH} — run export_onnx.py first", file=sys.stderr)
        return 1

    rows_x: list[list[float]] = []
    labels: list[int] = []
    with CSV_PATH.open(newline="", encoding="utf-8") as f:
        for rec in csv.DictReader(f):
            try:
                feats = [float(rec[k]) for k in FEATURES]
                label = int(rec["SEPSIS_ONSET"])
            except (KeyError, ValueError):
                continue
            # Append only after BOTH conversions succeed — a bad label
            # must not leave orphan feature rows in the baseline.
            rows_x.append(feats)
            labels.append(label)
    if not rows_x:
        print("no usable rows in sepsis_features.csv", file=sys.stderr)
        return 1

    import onnxruntime as ort

    session = ort.InferenceSession(str(ONNX_PATH), providers=["CPUExecutionProvider"])
    x = np.array(rows_x, dtype=np.float32)
    outputs = session.run(None, {session.get_inputs()[0].name: x})
    p1 = None
    for out in outputs:
        arr = np.asarray(out)
        if arr.ndim == 2 and arr.shape[1] == 2:
            p1 = arr[:, 1]
            break
    if p1 is None:
        p1 = np.asarray(outputs[0]).reshape(-1)
    p1 = p1.astype(float)

    baseline = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_csv": CSV_PATH.name,
        "onnx_model": ONNX_PATH.name,
        "alert_threshold": ALERT_THRESHOLD,
        "n_samples": len(rows_x),
        "label_prevalence": float(np.mean(labels)),
        "features": {
            name: _stats(np.array([r[i] for r in rows_x], dtype=float))
            for i, name in enumerate(FEATURES)
        },
        "p_sepsis_onset1": {
            **_stats(p1),
            "alert_rate": float(np.mean(p1 >= ALERT_THRESHOLD)),
        },
    }
    OUT_PATH.write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT_PATH} ({len(rows_x)} samples, alert_rate={baseline['p_sepsis_onset1']['alert_rate']:.4f})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
