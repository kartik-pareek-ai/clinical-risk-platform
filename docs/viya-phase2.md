# Phase 2 — SAS Viya Live Integration Guide

Goal: train the Sepsis champion in **SAS Viya for Learners**, export an
ONNX artifact for the Tier-A hot path, and wire the Tier-B REST adapter
to your live Viya tenant.

> **Verified tenant facts (2026-12-04, Viya LTS 2026.03,
> `vfl-033.engage.sas.com`, CAS `cas-shared-default`):**
> interactive OAuth Bearer works; identity/Job/Compute APIs work;
> `GET /cas-shared-default-http/cas/nodeNames` returns 200;
> `astore.score` exists (Studio scoring verified); `astin` actionset is
> **unavailable**; `client_credentials` is advertised by OAuth discovery
> but no usable client is confirmed. See `docs/SAS_VIYA_ACCESS_SETUP.md`
> for the full evidence log and remaining checklist.

## What you need from your Viya portal

1. **Base URL** — `https://vfl-033.engage.sas.com`.
2. **Bearer token** — interactive OAuth token (client-credentials for a
   service account is advertised but unconfirmed; see the setup doc).
   Token TTL is short — the adapter reads `SAS_VIYA_USER_TOKEN` per
   process start; refresh and restart when it expires.
3. **CAS reachability** — confirmed working:
   `curl -H "Authorization: Bearer $TOKEN" "$BASE/cas-shared-default-http/cas/nodeNames"`.

## Step-by-step: train + publish the Sepsis model

1. **Prepare the feature table.** In SAS Studio, load de-identified
   vitals into CAS. Required columns (all numeric, no identifiers):

   ```
   PATIENT_TOKEN VARCHAR   -- pt-… token from the ingest pipeline
   WINDOW_ID     VARCHAR   -- scoring-window id (champion/challenger pairing)
   SPO2, SYSTOLIC_BP, TEMPERATURE, WBC  -- float, the 4-vital contract
   SEPSIS_ONSET  -- 0/1 label (from your outcome data)
   ```

   Upload via Studio's **Upload Data** task or CASLIB table upload.
   Table name: `CASUSER.SEPSIS_FEATURES`. Note the deployed champion
   ASTORE currently expects a *different* 5-input schema (HR, RR, SpO2,
   SBP, Temp) — see gap-analysis V1a; retrain on this contract before
   live scoring.

2. **Run the training script.** Open `sas/models/sepsis_train.sas` in
   SAS Studio — define `libname SASMODELS "<path>";` first (item stores
   cannot live in CAS). It partitions patients (every 5th sorted
   PATIENT_TOKEN → holdout), fits PROC LOGISTIC on TRAIN, stores the
   model, and scores the unseen VALIDATION partition via PROC PLM.

3. **Publish to Model Manager.** In Studio: **Models** pane → publish
   the stored model → project `CLINICAL_RISK`, version `1.0.0`.

4. **Export ONNX (Tier A).** Follow `sas/models/sepsis_export_onnx.sas`:
   Models pane → model → **Export → ONNX**, download `.onnx` +
   `metadata.json`. Verify input order `["SPO2","SYSTOLIC_BP",
   "TEMPERATURE","WBC"]` matches `FEATURE_ORDER` in
   `backend/app/sas/tier_a.py`.

5. **Place the artifact** on the scoring worker:

   ```bash
   # .env:
   SCORING_ADAPTER=onnx
   ONNX_SEPSIS_MODEL_PATH=/models/sepsis_tier_a.onnx
   ```

## Step-by-step: Tier-B live REST

```bash
# .env
SCORING_ADAPTER=viya_rest
SAS_VIYA_BASE_URL=https://vfl-033.engage.sas.com
SAS_VIYA_USER_TOKEN=<bearer>
SAS_CAS_HTTP_PATH=/cas-shared-default-http/
SAS_VIYA_ASTORE_NAME=CASUSER.SEPSIS_CHAMPION_ASTORE   # or Model Manager model ref
```

The adapter now speaks **CAS REST v4** (`{prefix}cas/...`): creates a
session, uploads the batch via `table.upload` (CSV), invokes
`astore.score` (defaults `SAS_VIYA_SCORE_ACTIONSET=astore`,
`SAS_VIYA_SCORE_ACTION=score`), reads the scored table back, and drops
temp tables + session. `SAS_VIYA_SCORE_EXTRA_ARGS` accepts a JSON object
merged into the action args — use it to correct `astore.score`
argument names if the tenant's payload differs (still unverified).

## What to send me when ready

- [x] Viya base URL — `vfl-033.engage.sas.com` (LTS 2026.03)
- [x] CAS reachability — `/cas-shared-default-http/cas/nodeNames` → 200
- [ ] A sanitized `astore.score` action-parameter listing
      (`GET .../cas/actions/astore.score`) so arg names can be pinned
- [ ] The exported `.onnx` + `metadata.json` (drop in `models/` — gitignored)
- [ ] Confirmation which feature contract the champion ASTORE uses
      (current: 5 inputs HR/RR/SpO2/SBP/Temp — platform contract is 4)
- [ ] Label definition for `SEPSIS_ONSET`

## CASL script index

| Script | Purpose |
|---|---|
| `sas/models/sepsis_train.sas` | Patient-level partition → PROC LOGISTIC → PROC PLM holdout scoring |
| `sas/models/sepsis_export_onnx.sas` | ONNX export instructions (UI + REST) + model-restore check |
| `sas/models/sepsis_drift_report.sas` | z-shift + alert-rate delta + champion/challenger pairing |
