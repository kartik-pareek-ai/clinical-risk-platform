# System Architecture

Multi-tenant clinical analytics & decision-support platform. SAS Viya is
the authoritative model factory/governance plane; FastAPI is the
application/integration plane; Postgres enforces tenancy and the
21 CFR Part 11 audit chain.

## Topology

```mermaid
flowchart LR
    subgraph Edge
        EHR[EHR / FHIR R4 Producer]
        GW[API Gateway<br/>OIDC JWT · rate limit]
    end

    subgraph App["FastAPI Application Plane"]
        ING[Ingest Service<br/>FHIR R4 validate · dedupe]
        TOK[PHI Tokenizer + Vault<br/>AES-256-GCM envelope · KMS]
        WRK[Scoring Worker<br/>Redis Streams micro-batch]
        ADP{Scoring Adapter}
    end

    subgraph SAS["SAS Viya Plane (model factory)"]
        MM[Model Manager<br/>champion/challenger]
        CAS[CAS compute<br/>training · ASTORE · drift]
    end

    subgraph Data
        PG[(PostgreSQL<br/>RLS · hash-chained audit)]
        RD[(Redis Streams<br/>DLQ per tenant)]
        ONNX[(ONNX artifacts)]
    end

    UI[React Clinical Dashboard<br/>SSE risk feed]

    EHR -->|Bundle POST /api/v1/fhir/ingest| GW --> ING
    ING --> TOK --> PG
    ING -->|enqueue| RD --> WRK
    WRK --> ADP
    ADP -->|Tier A sub-50ms| ONNX
    ADP -->|Tier B REST| SAS
    SAS -.exports artifacts.-> ONNX
    MM --> CAS
    WRK -->|risk_scores + reason codes| PG
    PG --> UI
    WRK -.audit events.-> PG
```

## FHIR payload lifecycle

1. **Gateway** — OIDC bearer validation (JWKS), per-tenant rate limit,
   payload-size cap.
2. **Validate** — `validate_bundle()`: resourceType whitelist
   (Patient, Observation, DiagnosticReport, Encounter, MedicationRequest,
   Condition, Procedure, DocumentReference), id/versionId dedupe keys,
   canonical-JSON sha256 per resource.
3. **Tokenize** — `patient_token = HMAC(tenant_id : Patient.id)`; Patient
   resources are envelope-encrypted into `phi_vault`. Analytics sees tokens
   only.
4. **Persist** — idempotent insert into `fhir_resources` (UNIQUE on
   tenant+type+id+versionId), hash-chained `audit_log` entry.
5. **Enqueue** — JSON event onto `ingest:{tenant_id}` Redis Stream
   (maxlen 100k); failures route to `ingest:{tenant_id}:dlq`.
6. **Score** — worker micro-batches (N=50 or 3s window) and calls the
   configured adapter:
   - `mock` — deterministic simulator (dev/CI)
   - `onnx` — Tier A hot path, in-process ONNX Runtime on artifacts
     exported from SAS Model Manager
   - `viya_rest` — Tier B, CAS REST actions via `cas-shared-default-http`
     with interactive user Bearer token (Viya for Learners compatible)
7. **Persist scores** — `risk_scores` rows carry model_id, model_version,
   champion_flag, score, risk_band, reason_codes, feature_hash — full
   21 CFR Part 11 model traceability.
8. **Render** — dashboard polls/SSE `GET /api/v1/risk`; reason codes are
   mandatory in every score payload.

## Latency budget

| Stage | Target p95 |
|---|---|
| Gateway + FHIR validate + tokenize | ≤ 60 ms |
| Queue + micro-batch wait | ≤ 3 000 ms (window) |
| Score (ONNX) / (Viya REST) | ≤ 50 ms / ≤ 800 ms |
| Persist + audit | ≤ 40 ms |
| **End-to-end (Tier A)** | **~150–500 ms** |

## Multi-tenancy

Isolation enforced at three layers: Postgres RLS (`app.tenant_id` GUC set
per connection checkout), tenant-keyed Redis streams, and tenant-scoped
CAS libnames on the SAS side. Application-layer `WHERE tenant_id` is
never the sole control.

## Failure handling

- **SAS/CAS down** → circuit breaker opens; events accumulate in Redis
  Streams (durable) and drain on recovery; sustained failure → DLQ.
- **DB write failure** → event stays unacked in stream, retried.
- **Duplicate delivery** → idempotency keys on `fhir_resources` and
  consumer-group at-least-once semantics with ack-after-persist.
