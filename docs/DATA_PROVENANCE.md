# Dataset Provenance — Sepsis Early Warning Model

**Status:** UNVERIFIED — do not cite as clinical evidence · **Last updated:** 2026-12-04

This document tracks the provenance, licensing, and scientific validity of
every dataset used to train or evaluate platform models. Per project rules,
unverified data is never described as a clinical dataset.

## 1. Current dataset: `models/sepsis_features.csv`

| Field | Value |
|---|---|
| File | `models/sepsis_features.csv` (1,000 rows) |
| Columns | `PATIENT_TOKEN, HEART_RATE, RESPIRATORY_RATE, SYSTOLIC_BP, TEMPERATURE, SPO2, WBC, SEPSIS_ONSET` |
| Target | `SEPSIS_ONSET` binary; observed prevalence ≈ 2.6% (26/1000) |
| Patient IDs | `pt-00001`…`pt-01000` — synthetic-looking sequential tokens |
| Original source | **Unknown / unverified** |
| Owner/provider | **Unknown** |
| License / access terms | **None on file** |
| Collection methodology | **Unknown** |
| Version / date | **Unknown** |

### Assessment

- The sequential `pt-NNNNN` identifiers and absence of any source metadata
  indicate this file is almost certainly **synthetically generated or
  derived from a teaching extract**, not a licensed clinical dataset.
- Its 8-column schema does not match the 4-vital SAS serving contract
  (`SPO2, SYSTOLIC_BP, TEMPERATURE, WBC`) — HR/RR exist here but are not
  scored inputs.
- **It must not be used to claim model performance.** The ONNX artifact
  trained on it (`models/sepsis_tier_a.onnx`) is a *pipeline-verification*
  artifact: it proves the export→serve→explain path works end-to-end. It is
  not a clinically meaningful predictor.

## 2. Candidate replacement datasets (properly licensed)

| Dataset | Access | Notes |
|---|---|---|
| **PhysioNet MIMIC-IV** (v2.x/v3.x) | Credentialed — free for research after CITI training + PhysioNet credentialing | Gold standard ICU data; sepsis labels derivable from SOFA/Sepsis-3 criteria; requires credentialed access, DUA, no re-identification, no redistribution |
| **PhysioNet eICU Collaborative Research Database** | Credentialed — similar terms | Multi-center ICU; good for external validation |
| **eICU-CRD / HiRID / SICdb** | Varies | Secondary options for external validation |

### Requirements before use

1. PhysioNet account + CITI "Data or Specimens Only Research" training.
2. Sign the dataset DUA; record version, access date, and terms here.
3. Derive sepsis labels with a **documented, reproducible rule**
   (e.g., Sepsis-3: suspected infection + SOFA ≥2) — the label definition
   is a clinical decision, not a data decision.
4. Feature engineering must respect **prediction-time availability**:
   only vitals/labs knowable at scoring time; no future leakage.
5. Never commit raw or re-identifiable extracts to GitHub — derived,
   de-identified feature tables only, and only if the license permits.

## 3. Validation plan once a licensed dataset lands

**Harness status (2026-12-04):** `models/evaluate.py` implements the
patient-level split (sorted `PATIENT_TOKEN`, every 5th patient →
holdout — identical to `sepsis_train.sas`) and the full metric suite
below. `models/export_onnx.py` now uses the same split, so Python and
SAS partitions are reproducibly aligned. `models/evaluation_report.json`
holds the latest run — **on the unverified CSV**, so it demonstrates
pipeline correctness only.

- Patient-level split (hash on patient token — mirrors
  `sas/models/sepsis_train.sas` PARTITION logic). ✅ implemented
- Temporal split where timestamps exist. ⬜ pending licensed data
- Metrics: AUROC, AUPRC (prevalence is low — AUPRC is the honest metric),
  sensitivity/specificity at a clinically chosen threshold, Brier score,
  calibration curve, decision-curve analysis. ✅ metrics implemented
  (DCA pending)
- Class-imbalance handling documented (no accuracy-only optimization).
  ✅ four candidates compared: logistic balanced/plain, RF, HistGBM
- ONNX↔SAS parity test with a documented numeric tolerance.
  ⬜ blocked on live Viya (Phase 2)
- Subgroup analysis requires protected attributes — these live only in
  the encrypted PHI vault by design; analysis must happen inside the
  governed environment, never on exported tokens. ⬜ pending

## 4. Open questions (blockers)

- [ ] Does the university SAS environment host a licensed clinical
      extract already (the original `SEPSIS_FEATURES` source)?
- [ ] PhysioNet credentialing — who owns the account and DUA?
- [ ] Label definition sign-off (Sepsis-3 vs. NEWS2 vs. custom).
- [ ] Intended use statement + clinical champion review.
