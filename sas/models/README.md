# SAS Model Scripts

CASL programs that run inside **SAS Studio** / **SAS Model Studio** on
a SAS Viya deployment with an open CAS session. They train the Sepsis
Early Warning champion model, publish it to Model Manager, export the
ONNX artifact for the Tier-A hot path, and produce drift summaries.

| Script | Purpose | Executable? |
|---|---|---|
| `sepsis_train.sas` | Patient-level TRAIN/VALIDATION split → PROC LOGISTIC champion on the 4-vital contract → holdout scoring + AUC sanity check | Yes |
| `sepsis_export_onnx.sas` | ONNX export runbook — Model Manager UI or Model Repository REST; includes a CAS-side existence check | Runbook + check |
| `sepsis_drift_report.sas` | Per-feature z-shift + alert-rate delta vs baseline; PSI/KS deferred to Model Studio or the platform's `/api/v1/drift/sepsis` | Yes |

## Contract (must match the platform exactly)

- **Response:** `SEPSIS_ONSET` (0/1) — appears left of `MODEL`, never in `CLASS`.
- **Predictors:** exactly `SPO2`, `SYSTOLIC_BP`, `TEMPERATURE`, `WBC`
  (the `dmcas_scoreinputs.json` contract — 4 float32 columns, in that order).
- **Input table:** `CASUSER.SEPSIS_FEATURES` with `PATIENT_TOKEN` for
  leakage-free partitioning plus `WINDOW_ID` for champion/challenger
  pairing — see `docs/DATA_PROVENANCE.md`.
- **Model store:** `PROC LOGISTIC STORE` writes an item store that
  cannot live in CAS — define `libname SASMODELS "<path>";` (any
  writable SAS-engine library) before running `sepsis_train.sas`.

## Run order

1. Load `SEPSIS_FEATURES` into CAS (see step 1 of `sepsis_train.sas`).
2. `sepsis_train.sas` → verify `CASUSER.SEPSIS_HOLDOUT` metrics.
3. Publish `SASMODELS.SEPSIS_LR_MODEL` in Model Manager
   (project `CLINICAL_RISK`).
4. `sepsis_export_onnx.sas` → place artifact at
   `models/sepsis_tier_a.onnx` **before** `docker compose build`.
5. `sepsis_drift_report.sas` weekly, or rely on `GET /api/v1/drift/sepsis`.

> Model promotion is a human approval step in SAS Model Manager — there
> is intentionally **no** `/api/v1/admin/models/promote` endpoint yet
> (tracked in `docs/PRODUCTION_GAP_ANALYSIS.md`, finding B3).
