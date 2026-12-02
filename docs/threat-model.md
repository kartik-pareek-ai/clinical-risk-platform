# Threat Model — Clinical Risk Platform

Scope: FastAPI ingest/scoring plane, Postgres PHI + audit stores, Redis
Streams, SAS Viya integration, React dashboard. Methodology: STRIDE per
component + healthcare-specific abuse cases.

## Assets

| Asset | Sensitivity |
|---|---|
| PHI vault payloads (names, DOB, full FHIR Patient) | Critical (HIPAA PHI) |
| De-identified vitals/labs + risk scores | High (re-identification risk) |
| Audit chain | High (Part 11 evidentiary value) |
| OIDC tokens / SAS user token | Critical (credential) |
| ONNX model artifacts | Medium (IP + clinical safety) |

## STRIDE summary

| Threat | Vector | Control |
|---|---|---|
| **S** Spoofing | Stolen bearer token; forged service calls | OIDC JWKS validation (iss/aud/exp); no anonymous endpoints except `/health`; dev static token disabled in prod |
| **T** Tampering | Audit log edit; score manipulation; FHIR injection | Append-only audit + hash chain + immutability trigger; RLS; parameterized queries only; FHIR whitelist validation |
| **R** Repudiation | Clinician denies alert action | Audit log records actor/action/object/timestamp; break-glass grants logged with justification + expiry |
| **I** Information disclosure | PHI in logs; cross-tenant bleed; token leakage | PHI tokenized before analytics; envelope encryption; RLS; log-scrubber middleware (Phase 1); TLS 1.3 at the edge; the compose-internal `api:8000` hop is plaintext and restricted to the trusted dev network (mTLS planned for Phase 4) |
| **D** Denial of service | Oversized bundles; SAS latency collapse | Payload cap (5 MB), entry cap (500), per-tenant rate limits, circuit breaker, Redis Streams buffer, DLQ |
| **E** Elevation | Role abuse; re-identification without audit | RBAC (admin/clinician/auditor/viewer/breakglass); break-glass is time-boxed + fully audited; `phi_reader` DB role separate from `app` |

## Healthcare-specific abuse cases

1. **Cross-tenant PHI access** — mitigated by RLS + tenant-keyed streams +
   separate CAS schemas; verified by `tests/test_rls_isolation.py` (Phase 1).
2. **Re-identification via linkage** — analytics plane stores tokens +
   bucketed age only; DOB/full identity confined to encrypted vault.
3. **Prompt-injection via FHIR narrative** — `text`/`div` fields are
   treated as untrusted; React escapes all rendered content; SAS inputs
   are numeric feature vectors only.
4. **Model drift / stale champion** — model_registry records version +
   promotion timestamps; every score row pins model version.
5. **SAS credential exposure** — Viya adapter uses interactive user token
   from env only; never logged; token never leaves server-side worker.

## Secrets handling

- All secrets via env vars / KMS; `.env` gitignored; `.env.example` has
  placeholders only.
- Startup validation rejects missing secrets in production mode.
- Local KEK provider hard-fails when `APP_ENV=production`.

## Known Phase-0 gaps (tracked for Phase 1)

- [ ] mTLS between services (compose network is trusted-dev only)
- [ ] Log scrubbing middleware for PHI patterns
- [ ] Secrets manager integration (AWS Secrets Manager / Vault)
- [ ] RLS integration tests against live Postgres
- [ ] Pen-test + HIPAA Security Rule gap assessment
