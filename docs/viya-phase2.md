# Phase 2 — SAS Viya Live Integration Guide

Goal: train the Sepsis champion in **SAS Viya for Learners**, export an
ONNX artifact for the Tier-A hot path, and wire the Tier-B REST adapter
to your live Viya tenant.

## What you need from your Viya portal

1. **Base URL** — e.g. `https://od-<region>.academy.sas.com` (your Learners
   server URL; find it under your course/tenant page).
2. **Interactive user Bearer token** — the Tier-B adapter uses a *user*
   token (service-account `client_credentials` is restricted on Learners):
   - Log into Viya → your profile → **Generate Access Token** (or use
     `POST /auth/oauth/token` with `grant_type=password` + your Viya
     credentials and the `sas.cli` / Viya web client id).
   - Token TTL is short (~hours) — the adapter reads
     `SAS_VIYA_USER_TOKEN` per process start; refresh and restart the
     worker when it expires.
3. **CAS HTTP path** — confirm `cas-shared-default-http` is reachable:
   `curl -H "Authorization: Bearer $TOKEN" "$BASE/cas-shared-default-http/caspg3/servers"`.

## Step-by-step: train + publish the Sepsis model

1. **Prepare the feature table.** In SAS Studio, load de-identified
   vitals into CAS. Required columns (all numeric, no identifiers):

   ```sql
   PATIENT_TOKEN VARCHAR   -- the pt-… token from our ingest pipeline
   HEART_RATE, RESPIRATORY_RATE, SYSTOLIC_BP, TEMPERATURE, SPO2, WBC  -- float
   SEPSIS_ONSET  -- 0/1 label (from your outcome data)
   ```

   Upload via Studio's **Upload Data** task or CASLIB table upload.
   Table name: `CASUSER.SEPSIS_FEATURES`.

2. **Run the training script.** Open `sas/models/sepsis_train.sas` in
   SAS Studio and run it. It trains a logistic-regression champion and
   scores a holdout. For production-grade models, prefer **SAS Model
   Studio AutoML** (gradient boosting / random forest) — same input
   contract.

3. **Publish to Model Manager.** In Studio: **Models** pane → right-click
   the trained model → **Publish** → destination *Model Manager*,
   project `CLINICAL_RISK`, version `1.0.0`. This is the governance
   record — lineage, versioning, champion/challenger all live here.

4. **Export ONNX (Tier A).** Follow `sas/models/sepsis_export_onnx.sas`:
   Models pane → model → **Export → ONNX**, download `.onnx` +
   `metadata.json`. Verify `metadata.json` input order matches
   `_FEATURE_ORDER` in `backend/app/sas/onnx_runtime.py`.

5. **Place the artifact** on the scoring worker:

   ```bash
   # compose: mount ./models into the worker
   # .env:
   SCORING_ADAPTER=onnx
   ONNX_SEPSIS_MODEL_PATH=/models/sepsis_champion.onnx
   ONNX_READMISSION_MODEL_PATH=/models/readmission_challenger.onnx   # phase 3
   ```

## Step-by-step: Tier-B live REST (optional, for validation)

```bash
# .env
SCORING_ADAPTER=viya_rest
SAS_VIYA_BASE_URL=https://<your-learners-host>
SAS_VIYA_USER_TOKEN=<bearer-from-step-2>
SAS_CAS_HTTP_PATH=/cas-shared-default-http/
```

Then `docker compose up -d worker` and submit a FHIR bundle — scores
flow through `caspg3/actionsets/*` calls logged at DEBUG.

> **Known Phase-2 refinement:** the adapter currently ships feature rows
> inline for the mock contract. For real CAS, rows are uploaded via
> `tableUpsertCas` and the scoring actionset is invoked by name — the
> exact actionset registration (publish scoring model → CAS destination)
> is the remaining wire-up once your model exists in Model Manager.

## What to send me when ready

- [ ] Viya base URL (host only — no token in chat; put it in `.env`)
- [ ] Confirmation `GET {base}/cas-shared-default-http/caspg3/servers` returns 200 with your token
- [ ] The exported `.onnx` + `metadata.json` (drop in `models/` — gitignored, or share via a private channel)
- [ ] Feature column names/order from your training table (must match the six vitals above)
- [ ] Label definition for `SEPSIS_ONSET` (so reason-code thresholds align)

## CASL script index

| Script | Purpose |
|---|---|
| `sas/models/sepsis_train.sas` | Train champion, score holdout |
| `sas/models/sepsis_export_onnx.sas` | ONNX export instructions (UI + REST) |
| `sas/models/sepsis_drift_report.sas` | PSI/drift + champion-challenger monitoring |
