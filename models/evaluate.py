"""Scientific evaluation harness for sepsis model candidates.

Runs a LEAKAGE-FREE, PATIENT-LEVEL evaluation that mirrors the SAS
training contract (sas/models/sepsis_train.sas): patients are sorted by
PATIENT_TOKEN and every 5th distinct patient is held out — all windows
of a patient stay in one partition.

Candidate models are scored on the IDENTICAL holdout so comparisons are
apples-to-apples. Metrics follow clinical-ML practice for low-prevalence
tasks: AUROC **and** AUPRC (accuracy is misleading at ~2.6% prevalence),
Brier score, per-threshold sensitivity/specificity/PPV/F1, alert rate
(alert burden), and a decile calibration table.

IMPORTANT: models/sepsis_features.csv is UNVERIFIED provenance (see
docs/DATA_PROVENANCE.md). Numbers produced here validate the *pipeline*,
not clinical performance. Do not cite them as clinical evidence.

Usage:
    python evaluate.py [--data sepsis_features.csv] [--out evaluation_report.json]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

FEATURES = ["SPO2", "SYSTOLIC_BP", "TEMPERATURE", "WBC"]
TARGET = "SEPSIS_ONSET"
THRESHOLDS = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]


def patient_partition(df: pd.DataFrame) -> pd.Series:
    """Mirror sepsis_train.sas: sort distinct PATIENT_TOKENs, every 5th
    patient -> VALIDATION. Deterministic for a given input table."""
    tokens = sorted(df["PATIENT_TOKEN"].unique())
    val_tokens = {t for i, t in enumerate(tokens) if i % 5 == 4}
    return df["PATIENT_TOKEN"].isin(val_tokens).map(
        {True: "VALIDATION", False: "TRAIN"}
    )


def _metrics(y_true: np.ndarray, p: np.ndarray) -> dict:
    out: dict = {
        "n": int(len(y_true)),
        "positives": int(y_true.sum()),
        "prevalence": float(y_true.mean()),
        "auroc": float(roc_auc_score(y_true, p)),
        "auprc": float(average_precision_score(y_true, p)),
        "brier": float(brier_score_loss(y_true, p)),
    }
    for t in THRESHOLDS:
        pred = (p >= t).astype(int)
        tn, fp, fn, tp = confusion_matrix(y_true, pred, labels=[0, 1]).ravel()
        out[f"t{t}"] = {
            "threshold": t,
            "sensitivity": float(recall_score(y_true, pred, zero_division=0)),
            "specificity": float(tn / (tn + fp)) if (tn + fp) else 0.0,
            "precision": float(precision_score(y_true, pred, zero_division=0)),
            "f1": float(f1_score(y_true, pred, zero_division=0)),
            "alert_rate": float(pred.mean()),
            "tp": int(tp), "fp": int(fp), "fn": int(fn), "tn": int(tn),
        }
    # Decile calibration table on predicted probability.
    bins = np.quantile(p, np.linspace(0, 1, 11))
    bins[0], bins[-1] = -np.inf, np.inf
    calib = []
    for lo, hi in zip(bins[:-1], bins[1:]):
        m = (p >= lo) & (p < hi)
        if m.sum() == 0:
            continue
        calib.append({
            "bin": f"[{lo:.3f},{hi:.3f})",
            "n": int(m.sum()),
            "mean_pred": float(p[m].mean()),
            "observed_rate": float(y_true[m].mean()),
        })
    out["calibration_deciles"] = calib
    return out


def candidates() -> dict[str, Pipeline]:
    return {
        "logistic_balanced": Pipeline([
            ("scaler", StandardScaler()),
            ("clf", LogisticRegression(max_iter=1000, class_weight="balanced")),
        ]),
        "logistic_plain": Pipeline([
            ("scaler", StandardScaler()),
            ("clf", LogisticRegression(max_iter=1000)),
        ]),
        "random_forest": Pipeline([
            ("clf", RandomForestClassifier(
                n_estimators=300, class_weight="balanced_subsample",
                random_state=42, n_jobs=-1)),
        ]),
        "hist_gbm": Pipeline([
            ("clf", HistGradientBoostingClassifier(
                class_weight="balanced", random_state=42,
                early_stopping=True)),
        ]),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", default="sepsis_features.csv")
    ap.add_argument("--out", default="evaluation_report.json")
    args = ap.parse_args()

    data_path = Path(args.data)
    df = pd.read_csv(data_path)
    missing = [c for c in FEATURES + [TARGET, "PATIENT_TOKEN"] if c not in df.columns]
    if missing:
        raise SystemExit(f"CSV missing required columns: {missing}")
    # Partition BEFORE dropping incomplete rows: SAS assigns buckets on
    # the full feature table, so filtering first would shift every later
    # patient's rank and silently change the holdout membership.
    part = patient_partition(df)
    df = df.dropna(subset=FEATURES + [TARGET])
    part = part.loc[df.index]
    train = df[part == "TRAIN"]
    hold = df[part == "VALIDATION"]
    print(f"rows={len(df)} train={len(train)} holdout={len(hold)} "
          f"holdout_patients={hold['PATIENT_TOKEN'].nunique()} "
          f"positives={int(hold[TARGET].sum())}")
    if hold[TARGET].nunique() < 2:
        raise SystemExit("Holdout has a single class — cannot compute metrics.")

    X_tr = train[FEATURES].astype(np.float32)
    y_tr = train[TARGET].astype(int)
    X_ho = hold[FEATURES].astype(np.float32)
    y_ho = hold[TARGET].astype(int).to_numpy()

    report = {
        "dataset": str(data_path),
        "provenance": "UNVERIFIED — pipeline validation only, not clinical evidence",
        "split": "patient-level: sorted PATIENT_TOKEN, every 5th -> VALIDATION (mirrors sepsis_train.sas)",
        "features": FEATURES,
        "n_train": int(len(train)),
        "n_holdout": int(len(hold)),
        "models": {},
    }

    for name, model in candidates().items():
        model.fit(X_tr, y_tr)
        p = model.predict_proba(X_ho)[:, 1]
        m = _metrics(y_ho, p)
        report["models"][name] = m
        print(f"{name:18s} AUROC={m['auroc']:.4f} AUPRC={m['auprc']:.4f} "
              f"Brier={m['brier']:.4f} alert@0.5={m['t0.5']['alert_rate']:.3f}")

    out_path = Path(args.out)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
