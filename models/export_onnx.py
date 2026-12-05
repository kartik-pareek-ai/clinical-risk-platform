"""Train the Tier-A sepsis champion locally and export to ONNX.

Mirrors the SAS Model Manager export contract (dmcas_scoreinputs.json):
  inputs : ["SPO2", "SYSTOLIC_BP", "TEMPERATURE", "WBC"]  (float32, [None, 4])
  target : SEPSIS_ONSET (binary 0/1)

SAS Viya remains the authoritative model factory; this script produces a
local baseline artifact so the Tier-A hot path is exercisable without a
live Viya tenant. Replace sepsis_tier_a.onnx with the SAS-exported
artifact when available — the inference contract is identical.

Usage:
    python export_onnx.py [--data sepsis_features.csv] [--out sepsis_tier_a.onnx]
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from skl2onnx import to_onnx
from skl2onnx.common.data_types import FloatTensorType

from evaluate import patient_partition

FEATURES = ["SPO2", "SYSTOLIC_BP", "TEMPERATURE", "WBC"]
TARGET = "SEPSIS_ONSET"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", default="sepsis_features.csv",
                        help="Path to the feature CSV (default: ./sepsis_features.csv)")
    parser.add_argument("--out", default="sepsis_tier_a.onnx",
                        help="Output ONNX path (default: ./sepsis_tier_a.onnx)")
    args = parser.parse_args()

    data_path = Path(args.data)
    if not data_path.exists():
        raise SystemExit(
            f"Dataset not found: {data_path}\n"
            "Place sepsis_features.csv next to this script or pass --data <path>."
        )

    df = pd.read_csv(data_path)
    missing_cols = [c for c in FEATURES + [TARGET] if c not in df.columns]
    if missing_cols:
        raise SystemExit(f"CSV missing required columns: {missing_cols}")

    y = df[TARGET].astype(int)
    print(f"Loaded {len(df)} rows from {data_path}")
    print(f"Class balance: {y.value_counts().to_dict()}")

    if y.nunique() < 2:
        raise SystemExit("SEPSIS_ONSET has a single class — cannot train.")

    # Patient-level split identical to sepsis_train.sas / evaluate.py:
    # sorted PATIENT_TOKEN, every 5th patient -> holdout. No patient
    # contributes rows to both sides (no leakage).
    part = patient_partition(df)
    train_df = df[part == "TRAIN"]
    test_df = df[part == "VALIDATION"]
    X_train = train_df[FEATURES].astype(np.float32)
    y_train = train_df[TARGET].astype(int)
    X_test = test_df[FEATURES].astype(np.float32)
    y_test = test_df[TARGET].astype(int)
    print(f"Split: {len(X_train)} train / {len(X_test)} holdout rows "
          f"({test_df['PATIENT_TOKEN'].nunique()} holdout patients)")

    model = Pipeline([
        ("scaler", StandardScaler()),
        ("clf", LogisticRegression(max_iter=1000, class_weight="balanced")),
    ])
    model.fit(X_train, y_train)

    proba = model.predict_proba(X_test)[:, 1]
    pred = (proba >= 0.5).astype(int)
    acc = accuracy_score(y_test, pred)
    try:
        auc = roc_auc_score(y_test, proba)
    except ValueError:
        auc = float("nan")
    print(f"Holdout accuracy: {acc:.4f}  ROC-AUC: {auc:.4f}")

    # skl2onnx: float32 input "input" [None, 4]; zipmap=False yields a
    # plain [n, 2] probability matrix — P_SEPSIS_ONSET1 = column 1.
    onnx_model = to_onnx(
        model,
        initial_types=[("input", FloatTensorType([None, len(FEATURES)]))],
        options={"zipmap": False},
        target_opset=17,
    )
    out_path = Path(args.out)
    with open(out_path, "wb") as f:
        f.write(onnx_model.SerializeToString())
    print(f"Exported ONNX model -> {out_path} "
          f"({out_path.stat().st_size / 1024:.1f} KiB)")
    print("Input order:", FEATURES)


if __name__ == "__main__":
    main()
