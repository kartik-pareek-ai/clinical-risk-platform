# Clinical Risk & Patient Deterioration Platform

[![CI](https://github.com/kartik-pareek-ai/clinical-risk-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/kartik-pareek-ai/clinical-risk-platform/actions/workflows/ci.yml)

Multi-tenant healthcare analytics and clinical decision support prototype
with real-time sepsis scoring and explainable reason codes. The bundled
dataset and thresholds have not been clinically validated. Readmission
scoring is planned and is not served by the platform. See
[production readiness](docs/PRODUCTION_READINESS.md).

## What it does

- **Synchronous risk scoring** — `POST /api/v1/score` and
  `POST /api/v1/fhir/score` return the exact SAS Model Manager output
  contract (`P_SEPSIS_ONSET0/1`, `EM_EVENTPROBABILITY`, `EM_PROBABILITY`,
  `I_SEPSIS_ONSET`, `EM_CLASSIFICATION`) plus `TIER_A_ALERT`, per-vital
  explainability, and a `request_id` on every call.
- **Two-tier scoring** — Tier-A runs a local ONNX Runtime model
  (a scikit-learn baseline trained by `models/export_onnx.py`, or a
  SAS-exported artifact dropped in at the same path); Tier-B targets
  SAS Viya/CAS scoring with a
  circuit breaker and safe fallback to the SAS export priors
  (`0.974` / `0.026`). Live REST scoring with a compatible ASTORE
  remains unverified.
- **FHIR R4 native** — ingests `Bundle`/`Observation` resources with
  LOINC-coded vitals and returns FHIR `RiskAssessment` resources
  alongside the SAS payload.
- **Enterprise dashboard** — React + TypeScript clinical triage UI:
  live vitals scorer with clinical presets, risk/explainability panel,
  audit feed, and system health.
- **Drift monitoring** — `GET /api/v1/drift/sepsis` compares recent
  scoring vitals and alert rates against a training baseline (PSI +
  z-shift) and reports `stable | moderate | drift | insufficient_data`.
- **Compliance-grade audit** — append-only, hash-chained Postgres audit
  log (21 CFR Part 11), PHI tokenization, per-tenant RLS, envelope
  encryption with pluggable KMS, and a structured JSONL scoring-audit
  trail.
- **Production-ready packaging** — Docker Compose for local dev and a
  hardened Kubernetes/kustomize bundle (non-root, read-only rootfs,
  probes, NetworkPolicy, resource limits).

## Tech stack

| Layer | Technology |
|---|---|
| API | Python 3.12, FastAPI, asyncpg, redis-py, ONNX Runtime, httpx |
| Data | PostgreSQL 16 (RLS, hash-chained audit), Redis 7 (streams/outbox) |
| ML | scikit-learn → skl2onnx pipeline; SAS Viya/CAS REST (Tier-B) |
| Interop | HL7 FHIR R4, LOINC-coded vitals, OIDC/JWKS auth |
| Frontend | React 19, TypeScript, Vite, Tailwind CSS |
| Deploy | Docker Compose, Kubernetes + Kustomize |

## Status

Phases 0–4 are merged to `main`: platform foundations, transactional
outbox, signed work envelopes, KMS rotation, log scrubber, Viya mock,
Tier-A ONNX training/export + scoring service, FHIR ingestion +
audit feed + clinical dashboard, Kubernetes manifests, drift
monitoring, and Tier-B Viya wiring with safe fallback. Live Tier-B
against a real Viya deployment is the remaining integration step —
see the Viya note under Phase 4 below.

## Architecture at a glance

```
FHIR R4 Bundle ──► API Gateway ──► FastAPI Ingest ──► PHI Token Vault
                                          │                │
                                          ▼                ▼
                                    Postgres (RLS)   Redis Streams
                                          │                │
                                          ▼                ▼
                              Hash-chained Audit    Scoring Worker
                              (21 CFR Part 11)      (micro-batch)
                                                               │
                                          ┌────────────────────┼─────────────┐
                                          ▼                    ▼             ▼
                                     ONNX Runtime        SAS Viya REST    SAS Viya Mock
                                     (Tier A hot path)   (Tier B live)    (local/CI)
                                                               │
                                                               ▼
                                              React Clinical Dashboard (SSE)
```

See `docs/architecture.md` for the full topology and data-flow lifecycle.

## Repository layout

| Path | Contents |
|---|---|
| `backend/` | FastAPI async microservice layer (ingest, auth, audit, scoring workers) |
| `backend/db/init/` | PostgreSQL init scripts — roles, RLS, hash-chained audit schema |
| `frontend/` | React + TypeScript + Tailwind clinical dashboard |
| `sas/models/` | CASL `.sas` training/publishing scripts for SAS Studio |
| `deploy/k8s/` | Kubernetes manifests — kustomize, hardened pods (Phase 4) |
| `docs/` | Architecture, threat model, compliance mapping, ADRs |

## Quick start (local)

```bash
cp .env.example .env          # fill in dev values
docker compose up --build -d  # postgres + redis + api + relay + worker + viya-mock + web
```

See `docs/local-setup.md` for prerequisites (Docker Desktop, Python 3.12,
Node 22) and end-to-end local walkthrough; `docs/oidc-setup.md` for
connecting a real IdP or minting local dev tokens.

> Tier-A scoring needs the ONNX artifact at `models/sepsis_tier_a.onnx`
> **before** `docker compose build` — generate it with
> `models/export_onnx.py` (see `docs/local-setup.md`). Without it the API
> still runs; `/api/v1/score` returns 503 and `/health` reports
> `scoring.tier_a: "unavailable"`.

## API surface

All endpoints require `Authorization: Bearer <token>` (dev: mint one with
`scripts/mint_dev_token.py`, or set `DEV_STATIC_TOKEN` in `.env`).

**`POST /api/v1/score`** — synchronous Tier-A sepsis score (clinician,
admin, integration). 4-vital SAS contract: `SPO2`, `SYSTOLIC_BP`,
`TEMPERATURE`, `WBC`.

```bash
curl -X POST http://localhost:8000/api/v1/score \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"SPO2":88,"SYSTOLIC_BP":85,"TEMPERATURE":39.2,"WBC":18,"patient_token":"pt-demo"}'
```

Returns the SAS output schema (`P_SEPSIS_ONSET0/1`, `EM_EVENTPROBABILITY`,
`EM_PROBABILITY`, `I_SEPSIS_ONSET`, `EM_CLASSIFICATION`) plus
`TIER_A_ALERT`, `explainability` (per-vital attribution), and
`request_id`. Missing/invalid vitals → fallback priors 0.974/0.026.
`P_SEPSIS_ONSET1` and `EM_EVENTPROBABILITY` are the event probability;
`EM_PROBABILITY` is the predicted class's probability, including when
the predicted class is no sepsis.

**`POST /api/v1/fhir/score`** — same scoring for FHIR R4 input. Accepts a
single `Observation` or a `Bundle` of Observations with LOINC-coded
vitals (SpO2 `59408-5`/`2708-6`, SBP `8480-6`, temp `8310-5`, WBC
`6690-2`); returns a FHIR `RiskAssessment` + the SAS payload per patient.

```bash
curl -X POST http://localhost:8000/api/v1/fhir/score \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{
    "resourceType": "Bundle", "type": "collection",
    "entry": [{"resource": {"resourceType": "Observation", "status": "final",
      "code": {"coding": [{"system": "http://loinc.org", "code": "59408-5"}]},
      "subject": {"reference": "Patient/p-1"},
      "effectiveDateTime": "2026-12-02T10:00:00Z",
      "valueQuantity": {"value": 88, "unit": "%"}}}]
  }'
```

**`GET /api/v1/audit/scores`** — paginated scoring-audit feed
(clinician, admin). `?limit=` (≤200), `?offset=`, `?alert_only=true`.
Newest first, scoped to the caller's tenant. Postgres stores the feed
and drift history by default. Existing installations should follow the
[upgrade and import steps](docs/OPERATIONS_RUNBOOK.md) before switching.

**`GET /api/v1/drift/sepsis`** — data/prediction drift report
(clinician, admin). `?window=` (10–5000, default 500) compares the
caller's recent scoring audit entries against the training baseline
(`models/sepsis_baseline.json`): per-vital PSI + mean z-shift, plus
P_SEPSIS_ONSET1 distribution and alert-rate delta. Status is
`stable` | `moderate` | `drift` | `insufficient_data`.

```bash
curl http://localhost:8000/api/v1/drift/sepsis?window=500 \
  -H "Authorization: Bearer $TOKEN"
```

Regenerate the baseline after retraining:

```bash
backend/.venv/Scripts/python models/build_baseline.py   # Windows
# backend/.venv/bin/python models/build_baseline.py     # Linux/macOS
```

**`GET /health`** — liveness + scoring-tier availability
(`scoring.tier_a`, `scoring.tier_b`, `scoring.hot_path`);
**`GET /health/ready`** — Postgres/Redis readiness.

The React dashboard (`frontend/`, served at `http://localhost:5173` in
dev or via compose `web`) provides the live vitals scorer with clinical
presets, the risk/explainability panel, and the triage audit feed.

Without Docker, run backend tests directly:

```bash
cd backend
python -m venv .venv && .venv/Scripts/activate   # Windows
pip install -r requirements-dev.txt
pytest
```

## Phase 4 — hot-path tiers, drift monitoring, Kubernetes

**Tier-B live Viya on the hot path.** `HOT_PATH_SCORER` controls how
`/api/v1/score` and `/api/v1/fhir/score` pick a scorer:

| Mode | Behavior |
|---|---|
| `auto` (default) | Tier-B Viya when `SAS_VIYA_BASE_URL` + `SAS_VIYA_USER_TOKEN` are set; falls through to Tier-A ONNX on any Tier-B failure (a circuit breaker skips Tier-B during sustained outages); flagged fallback priors (0.974/0.026) if a configured tier fails mid-request. With **no** tier configured at all, the endpoints return 503 |
| `tier_a` | ONNX only |
| `tier_b` | Viya only — unreachable Viya returns flagged fallback priors, never a fabricated score |

Tier-B performs a single-patient CAS round-trip (`tableUpsertCas` →
configurable scoring actionset, default `astin/runAstinScore` → scored
table readback → cleanup) and returns the same SAS output contract as
Tier-A, tagged `scoring_tier: "tier_b"`. The published artifact is
selected via `SAS_VIYA_ASTORE_NAME` (e.g.
`_9D11BA83DF49408F968B79D4986B2.astore`). Bearer tokens are only sent
to HTTPS endpoints (loopback/`viya-mock` excepted in dev).

> **Viya for Learners limitation.** `vfl-*.engage.sas.com` (SAS Viya
> for Learners) does **not** issue standalone OAuth Bearer tokens —
> it authenticates only via browser session cookies + `X-Csrf-Token`,
> so `SAS_VIYA_USER_TOKEN` cannot be used against it. Live Tier-B
> requires an **enterprise SAS Viya** deployment (or Viya 4) with an
> OAuth/Bearer-token-capable Logon Manager endpoint. Until then,
> leave `SAS_VIYA_BASE_URL`/`SAS_VIYA_USER_TOKEN` unset:
> `HOT_PATH_SCORER=auto` detects the missing/unreachable Tier-B and
> seamlessly serves Tier-A ONNX (when `sepsis_tier_a.onnx` is present),
> and `tier_b` mode degrades to flagged fallback priors — never a
> fabricated score. Note: setting the Viya vars to the compose
> `viya-mock` *with* a token selects Tier-B (the mock), not Tier-A.

**Drift monitoring.** `GET /api/v1/drift/sepsis` (above) plus
`sas/models/sepsis_drift_report.sas` for the SAS-side champion/
challenger report. The JSON baseline is generated by
`models/build_baseline.py` from `sepsis_features.csv` + the ONNX
artifact and ships in the image at `/models/sepsis_baseline.json`.

**Kubernetes.** `deploy/k8s/` is a kustomize bundle covering the full
stack — namespace, ConfigMap, Postgres + Redis (single-replica,
PVC-backed; swap for managed services in production), api/relay/worker,
and the web dashboard — with non-root containers, read-only root
filesystems, `RuntimeDefault` seccomp, dropped capabilities, liveness/
readiness probes, resource requests/limits, PVCs for Postgres/Redis/
audit logs, and a default-deny-ingress NetworkPolicy. DB init scripts
ship as a ConfigMap so roles + schema bootstrap on first boot.

```bash
# build & push images (names match kustomization.yaml images:)
docker build -f backend/Dockerfile -t ghcr.io/kartik-pareek-ai/clinical-risk-platform-api:latest .
docker build -f frontend/Dockerfile -t ghcr.io/kartik-pareek-ai/clinical-risk-platform-web:latest frontend/

# create the secrets Secret out-of-band (see deploy/k8s/secret.example.yaml)
kubectl -n clinical-risk create secret generic clinical-risk-secrets ...

kubectl apply -k deploy/k8s
kubectl -n clinical-risk rollout status deploy/api
```

See `deploy/k8s/README.md` for the full runbook.

## Compliance posture

- **HIPAA / GDPR:** PHI tokenized before analytics, envelope encryption (KMS-pluggable), per-tenant Postgres RLS, region-pinned tenants.
- **FDA 21 CFR Part 11:** append-only hash-chained audit log, model version traceability on every score, time-stamped records.
- **Security:** OAuth2/OIDC (JWKS), TLS 1.3 in transit, AES-256 at rest, RBAC/ABAC, circuit breakers + DLQ on all async paths.

> This software is a clinical decision-support tool. It does not replace
> clinician judgment. See `docs/threat-model.md` and `docs/compliance.md`.
