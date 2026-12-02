# Clinical Risk & Patient Deterioration Platform

Multi-tenant healthcare analytics and clinical decision support platform.
Real-time sepsis early-warning and 30-day readmission risk scoring with
explainable-AI reason codes, built for HIPAA / GDPR / FDA 21 CFR Part 11
environments.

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
| `infra/k8s/` | Kubernetes manifests (Phase 4) |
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
Newest first, scoped to the caller's tenant.

**`GET /health`** — liveness + `scoring.tier_a` availability;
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

## Compliance posture

- **HIPAA / GDPR:** PHI tokenized before analytics, envelope encryption (KMS-pluggable), per-tenant Postgres RLS, region-pinned tenants.
- **FDA 21 CFR Part 11:** append-only hash-chained audit log, model version traceability on every score, time-stamped records.
- **Security:** OAuth2/OIDC (JWKS), TLS 1.3 in transit, AES-256 at rest, RBAC/ABAC, circuit breakers + DLQ on all async paths.

> This software is a clinical decision-support tool. It does not replace
> clinician judgment. See `docs/threat-model.md` and `docs/compliance.md`.
