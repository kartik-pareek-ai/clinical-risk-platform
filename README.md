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
