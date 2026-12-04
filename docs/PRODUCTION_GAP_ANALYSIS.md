# Production Gap Analysis — Clinical Risk & Patient Deterioration Platform

**Audit date:** 2026-12-04 · **Audited commit:** `4e62162` (main) · **Scope:** full repository
(backend, frontend, DB schema, SAS programs, ML pipeline, Docker/K8s, CI, docs)

This document is the Phase-0 baseline for the enterprise hardening program.
Every finding is classified **Critical / High / Medium / Low**. Statuses used
later in `docs/PRODUCTION_READINESS.md`: PASS / FAIL / BLOCKED / NOT VERIFIED.
Nothing below is marked PASS without executed evidence.

---

## 1. Existing functionality (verified in code)

| Area | What exists | Evidence |
|---|---|---|
| Sync scoring API | `POST /api/v1/score` — 4-vital SAS contract, fallback priors, explainability, JSONL audit | `backend/app/api/score.py`, `app/sas/tier_a.py` |
| FHIR scoring | `POST /api/v1/fhir/score` — Bundle/Observation → per-patient RiskAssessment, contained-resource handling | `backend/app/api/fhir_score.py` |
| Async ingest pipeline | `POST /api/v1/fhir/ingest` → validate → tokenize → Postgres + PHI vault → transactional outbox → Redis Streams → scoring worker → `risk_scores` | `app/api/ingest.py`, `app/services/ingest.py`, `app/workers/*` |
| Audit | Hash-chained Postgres `audit_log` (SECURITY DEFINER `audit_append`, immutability trigger, `verify_chain`), plus JSONL scoring audit | `app/security/audit.py`, `db/init/02-schema.sql` |
| Tenant isolation | Postgres RLS `FORCE ROW LEVEL SECURITY` on all tenant tables, `app.tenant_id` GUC per request | `db/init/02-schema.sql`, `app/db/pool.py` |
| Encryption | Envelope encryption AES-256-GCM, versioned KEK ring, AWS KMS / Azure Key Vault providers | `app/security/kms.py`, `app/security/envelope.py` |
| PHI handling | HMAC patient tokens, PHI vault for Patient resources, log scrubber | `app/security/tokenizer.py`, `logscrub.py` |
| SAS adapters | Tier-A ONNX runtime, Tier-B Viya REST (CAS upload → actionset → readback → cleanup), mock, hot-path router with circuit breaker | `app/sas/*` |
| Drift | `GET /api/v1/drift/sepsis` — PSI/z-shift/alert-rate vs baseline JSON | `app/services/drift.py`, `app/api/drift.py` |
| Dashboard | React+TS+Tailwind: vitals scorer, risk panel, audit feed, health badge, pipeline scores | `frontend/src/*` |
| Packaging | Dockerfiles (non-root), compose stack, kustomize manifests w/ probes, NetworkPolicy, RWX audit PVC | `deploy/k8s/*`, `docker-compose.yml` |
| Tests | 125 backend tests (unit + integration-gated), ruff, oxlint, CI 3-job pipeline | `backend/tests/*`, `.github/workflows/ci.yml` |

## 2. Broken or incomplete functionality

| # | Finding | Severity | Evidence |
|---|---|---|---|
| B1 | `sas/models/sepsis_train.sas` defects **FIXED in code (PR #10), unverified by execution**: response var corrected, patient-level partition added, PROC PLM scores stored model, 4-feature contract. Residual: never run on live Viya — see V5. (Original audited defects: label in `CLASS`, 6 predictors vs 4-vital contract, holdout re-fit on same table = leakage, second `proc logistic` re-trained instead of scoring, `altertable` no-op.) | ~~Critical~~ → High (unverified) | `sas/models/sepsis_train.sas` |
| B2 | `sepsis_export_onnx.sas` and `sepsis_drift_report.sas` contain **no executable SAS** — comments/UI instructions only. Drift "report" does not compute PSI; export is a manual UI procedure. | **High** | `sas/models/*.sas` |
| B3 | `sas/models/README.md` references `POST /api/v1/admin/models/promote` — **endpoint does not exist**. `model_registry`, `breakglass_grants`, `audit_seals`, `dlq_events` tables exist but have **no API surface** — dead schema. | **High** | `sas/models/README.md`, `backend/app/api/*` |
| B4 | `scoring_worker` never reclaims **pending** (delivered-but-unacked) messages after a crash — `xreadgroup ">"` only reads new entries; stalled entries are stranded until manual `XAUTOCLAIM`. | **High** | `app/workers/scoring_worker.py` |
| B5 | A publish failure at the attempt limit does reach the DLQ via `_dlq_fallback`. The remaining gap: a crash during the claim that brings `attempts` to 10 leaves the row at `published_at NULL` with no DLQ entry — the claim query filters `attempts < 10`, so it is never retried or dead-lettered, only visible via `last_error`. | **High** | `app/workers/outbox_relay.py`, `03-outbox.sql` |
| B6 | Batch scoring failure DLQs **all** message ids including ones already individually DLQ'd, and ack ordering can double-count; no per-message retry counter — a transient SAS outage DLQs good events permanently. | **Medium** | `app/workers/scoring_worker.py` |
| B7 | `GET /api/v1/audit/scores` loads the entire JSONL tail (≤8 MiB) and sorts **in Python on every request** — fine at demo scale, degrades linearly; no caching/index. | **Medium** | `app/api/audit.py`, `app/services/score_audit.py` |
| B8 | `POST /api/v1/score` does **not** cap request body size (unlike `/fhir/ingest` which enforces 5 MiB) and does not validate extra/unknown keys or value ranges. | **Medium** | `app/api/score.py` |
| B9 | `audit_seal_interval_hours`, `data_retention_days`, `scoring_batch_window_ms` settings are **dead config** — no sealing job, no retention job, no time-window batching (count-only batches). | **Medium** | `app/config.py`, workers |
| B10 | `OnnxScoringAdapter` loads the model lazily but has **no artifact integrity check** (no hash/signature verification vs `model_registry.artifact_uri`), no model version from artifact metadata — hardcoded `0.1.0`. | **High** | `app/sas/onnx_runtime.py` |
| B11 | Async worker feature contract ≠ sync contract: FHIR ingest builds **6-feature** vectors (incl. heart_rate, respiratory_rate) consumed by `MockScoringAdapter`; ONNX/Tier-B consume exactly **4** vitals. Same `risk_scores` table stores both — mixed semantics, undocumented. | **High** | `app/fhir/features.py`, `app/sas/mock.py`, `app/sas/tier_a.py` |
| B12 | Readmission model: `ONNX_READMISSION_MODEL_PATH` setting exists; **no implementation, no task routing, no training script**. | **Medium** | `app/config.py`, `app/sas/factory.py` |

## 3. Incorrect implementations

| # | Finding | Severity |
|---|---|---|
| I1 | SAS `proc logistic` block: response in `CLASS`, predictors unnamed-by-role, wrong CAS syntax — see B1 (**fixed in code, PR #10; execution unverified**). | Critical → High (unverified) |
| I2 | `EM_PROBABILITY = max(P0,P1)` semantics: for low-prevalence sepsis this reports ~0.97 for *healthy* patients; any consumer reading it as "risk" is misled. Document or rename before external exposure. | High |
| I3 | `risk_band()` thresholds (0.35/0.60/0.80) and `TIER_A_ALERT_THRESHOLD=0.5` are **arbitrary**, not derived from prevalence/alert-burden analysis. Alert fatigue risk; must be re-derived during clinical validation. | High |
| I4 | `_canonical_json`/`feature_hash` use `repr(sorted(items))` — Python-repr hashing is not stable across versions/locale for floats; feature-hash provenance may not reproduce. | Medium |
| I5 | Drift PSI uses baseline decile edges; edge-equality handling was patched reactively — binning should be specified/tested against a reference implementation. | Low |

## 4. Security vulnerabilities / gaps

| # | Finding | Severity |
|---|---|---|
| S1 | **No rate limiting** on any endpoint — `/score`, `/fhir/score`, `/fhir/ingest` are unthrottled; ONNX inference is CPU-bound → trivial DoS vector. | **Critical** |
| S2 | **No CORS middleware, no security-headers middleware** (HSTS, X-Content-Type-Options, frame-ancestors). Currently "safe" only because browsers default-deny; a misconfigured proxy could expose APIs. | High |
| S3 | `DEV_STATIC_TOKEN` grants **admin** role. `is_production` treats any non-dev `APP_ENV` (including `staging`) as production and `_decode` refuses the token there — correct today, but nothing prevents an operator setting it in a dev-like environment that is network-exposed; add a startup warning when it is configured outside `development`. | Low |
| S4 | JWKS fetched via `httpx.get` with a 5 s timeout and a process-global cache; **the URL scheme is never validated** — an operator-set `http://` `OIDC_JWKS_URL` exposes the JWKS response to on-path tampering, letting an attacker substitute their own RSA key and forge tokens with arbitrary `tenant_id`/`role` (CWE-319). Production must require `https://` (loopback excepted in dev). | **High** |
| S5 | `phi_vault` decryption path exists (`phi_reader` role) but **no re-identification endpoint/audit flow** — break-glass is schema-only. | Medium |
| S6 | No dependency vulnerability scanning (pip-audit/npm audit), no container image scanning, no SBOM in CI. | High |
| S7 | `LOCAL_KEK` fallback `"dev-only-32-byte-master-key-change-me!!"` silently pads/truncates to 32 bytes — weak-key material possible if operator sets a short secret; `_pad_key` should reject <32-byte entropy in non-dev. | Medium |
| S8 | SSRF: `SAS_VIYA_BASE_URL` validated (https/loopback) — good; but `OIDC_JWKS_URL`, `DATABASE_URL`, `REDIS_URL` are operator-controlled (acceptable) and `/fhir/score` accepts arbitrary absolute Patient refs (hashed — OK). No outbound webhook/URL-fetch feature exists → SSRF surface is small. | Low |
| S9 | Frontend stores bearer token in `sessionStorage` (XSS-readable). Acceptable for dev dashboard; needs httpOnly-cookie or BFF pattern before enterprise exposure. | Medium |
| S10 | Audit JSONL file is world-readable inside container (`logs/`); contains vitals + tokens (not raw PHI) — restrict file perms and consider encryption at rest for the volume. | Low |

## 5. ML & clinical validation deficiencies

| # | Finding | Severity |
|---|---|---|
| M1 | **Dataset provenance unknown.** `models/sepsis_features.csv` (1000 rows, `PATIENT_TOKEN` = `pt-NNNNN`) shows no source/licence/version metadata; column set (8 cols incl. HR/RR) does not match the 4-vital SAS contract. Cannot be claimed as a clinical dataset — treat as synthetic/placeholder until `docs/DATA_PROVENANCE.md` is completed with a licensed source (e.g., MIMIC-IV via PhysioNet credentialed access). | **Critical** |
| M2 | No patient-level train/validation split anywhere in the Python pipeline (`export_onnx.py` does a random row split if any — verify); leakage risk is unassessed. | **Critical** |
| M3 | Metrics are accuracy + ROC-AUC only; missing AUPRC (correct for 2.6% prevalence), Brier/calibration, sensitivity/specificity at clinically chosen thresholds, decision-curve analysis. | High |
| M4 | No calibration analysis; `EM_PROBABILITY`/`P_SEPSIS_ONSET1` are presented without reliability evidence. | High |
| M5 | No missing-data mechanism analysis; fallback-to-priors is a blunt imputation with no clinical justification documented. | Medium |
| M6 | No subgroup/bias analysis (age/sex unavailable post-tokenization — itself a governance gap: fairness audit impossible without protected attributes in vault). | Medium |
| M7 | ONNX↔SAS parity is asserted in docs but **never measured** — no parity test artifact/tolerance exists. | High |
| M8 | No model card, intended-use statement, or clinical safety case. | High |

## 6. SAS integration deficiencies

| # | Finding | Severity |
|---|---|---|
| V1 | **CAS REST scoring payload unverified on the available tenant.** Interactive OAuth Bearer auth **works** on Viya LTS 2026.03 (`vfl-033.engage.sas.com`, `cas-shared-default`); identity/Job Execution/Compute APIs accessible; **CAS REST reachability CONFIRMED** (`/cas-shared-default-http/cas/nodeNames` → 200); `astore.score` exists and Studio scoring succeeded (`CASUSER.SEPSIS_CHAMPION_ASTORE` → `SEPSIS_TEST_SCORED`); `astin` actionset **unavailable**. **Not yet verified:** `astore.score` REST argument names, table.upload/readback shapes over REST, service-level (client-credentials/JWT-bearer) auth, Model Repository REST, egress rules. Adapter migrated to CAS REST v4 (`astore.score` + `SAS_VIYA_SCORE_EXTRA_ARGS` escape hatch); any failure → flagged fallback, never a fabricated score. See `docs/SAS_VIYA_ACCESS_SETUP.md`. | **Critical** (external dependency — PARTIALLY UNBLOCKED) |
| V1a | **ASTORE feature contract mismatch.** `SEPSIS_CHAMPION_ASTORE` expects 5 inputs (`HEART_RATE`, `RESPIRATORY_RATE`, `SPO2`, `SYSTOLIC_BP`, `TEMPERATURE`); the platform contract is 4 (`SPO2`, `SYSTOLIC_BP`, `TEMPERATURE`, `WBC`). Live scoring is impossible until one side is retrained/recontracted. | **Critical** |
| V2 | ~~`viya_rest.py` assumes unverified `caspg3` endpoints~~ **Transport migrated to verified CAS REST v4** (`/cas-shared-default-http/cas/` — session + `table.upload` + `astore.score` + readback). Residual: `astore.score` argument names and table upload/readback payload shapes remain unverified — `SAS_VIYA_SCORE_EXTRA_ARGS` covers arg drift; live run still required. | High → Medium |
| V3 | No SAS Model Manager registry sync — `model_registry` (Postgres) and SAS Model Manager are disconnected; champion/challenger exists only as a boolean column. | High |
| V4 | No SAS-side scoring service wrapper (Viya microservices / SAS Model Manager scoring API) — only raw CAS REST. | Medium |
| V5 | SAS training programs now target the 4-feature serving contract (PR #10) but have **never been executed** on a live Viya — PROC PLM/STORE/CAS syntax is version-validated only by review, not by a run. The deployed `SEPSIS_CHAMPION_ASTORE` still uses the old 5-input schema (see V1a). | High |
| V6 | No PROC HPFOREST/HPBOOST/GAMPL comparison — model choice is unjustified single Logistic Regression. | Medium |

## 7. Database & distributed-systems risks

| # | Finding | Severity |
|---|---|---|
| D1 | `outbox_claim_batch` is `SECURITY DEFINER` owned by the **bootstrap superuser** — bypasses RLS for all tenants by design; acceptable but must be documented + its `attempts` counter never resets on success-path republish (published rows keep attempts count). | Medium |
| D2 | No DB migration framework — `db/init/*.sql` runs once on first boot; schema evolution has no path (no Alembic/ Flyway). | High |
| D3 | No backup/restore/PITR runbook; `pgdata` PVC has no snapshot policy in manifests. | High |
| D4 | Connection pool `min_size=2, max_size=20` hardcoded; no pool metrics/timeout tuning per env. | Low |
| D5 | Redis Streams `maxlen=100000` trim is approximate (`~` not used — exact trim can be O(N)); consumer group has single static consumer `worker-1` — no horizontal scaling of scoring workers. | Medium |
| D6 | No idempotency key on `/fhir/ingest` beyond resource-hash dedup — a retried *bundle* with same resources is deduped, but a retried *scoring request* (`/score`) writes a new audit line each time (acceptable) while async path has no request-level dedup token. | Medium |
| D7 | Graceful shutdown: workers have `finally` close but no signal handling/drain — in-flight batches can be lost on SIGTERM (mitigated by pending-entry redelivery only if XAUTOCLAIM existed — see B4). | High |

## 8. Deployment & infrastructure gaps

| # | Finding | Severity |
|---|---|---|
| E1 | No staging environment definition; `.env.example` covers dev only; no environment separation docs. | High |
| E2 | No CI image build/push, no deploy pipeline, no rollback procedure. | High |
| E3 | K8s: no PodDisruptionBudget, no HPA, no PodSecurity admission labels (`pod-security.kubernetes.io/enforce`), seccomp is `RuntimeDefault` (good) but no `readOnlyRootFilesystem` verification test for *all* containers, no network policy egress rules (default-deny ingress only). | Medium |
| E4 | No observability: no metrics endpoint (`/metrics`), no tracing, no structured JSON logging config, no alerting rules, no Grafana dashboards. | **Critical** for enterprise ops |
| E5 | No SLOs defined; `/health/ready` checks only PG+Redis, not ONNX artifact or Viya reachability (by design cheap — but no deep-health endpoint exists). | Medium |
| E6 | Frontend Dockerfile exists but no frontend tests at all (no vitest/playwright). | Medium |
| E7 | `docker-compose.yml` requires 6 secrets with no `.env` committed (correct) but no `docker-compose.prod.yml` overlay or secrets-manager integration doc. | Low |

## 9. Missing enterprise capabilities

| # | Finding | Severity |
|---|---|---|
| X1 | No tenant provisioning/onboarding API; `tenants` rows must be inserted manually. | High |
| X2 | No role/permission management UI or API; roles hardcoded in `require_role` calls. | High |
| X3 | No model registry API (promote/rollback/champion-challenger) despite schema + docs referencing it. | High |
| X4 | No break-glass re-identification workflow (schema only). | High |
| X5 | No audit export (CSV/JSON bulk export for auditors), no data-retention enforcement job. | Medium |
| X6 | No usage metering/billing hooks (design only — do not fake). | Medium |
| X7 | No API versioning strategy beyond `/api/v1`; no OpenAPI publishing config check. | Low |
| X8 | Dashboard lacks: patient list/queue, timeline, trends, alert acknowledgement, data-quality indicators, model-monitoring views, admin screens. | High |
| X9 | No India-specific regulatory artifacts: DPDP Act assessment, ABDM/ABDM-HIE alignment, CDSCO SaMD classification analysis. | **Critical** for stated market |

## 10. Prioritized remediation plan

### Phase 1 — Correctness & reproducibility (this PR series)
1. Rewrite `sas/models/sepsis_train.sas` with correct PROC LOGISTIC/CAS syntax, explicit TRAIN/VALIDATION partition by `PATIENT_TOKEN`, 4-vital contract, real holdout scoring, and AUC/Brier output. *(Critical)*
2. Replace comment-only `sepsis_export_onnx.sas` / `sepsis_drift_report.sas` with executable CASL or honest "manual procedure" docs. *(High)*
3. Reconcile feature contract: pick **one** canonical feature set (recommend the 4-vital SAS contract for sepsis) across FHIR ingest → worker → all adapters; extend mock to it or document the 6-feature async path as a different task. *(Critical)*
4. Add request-size cap + input validation to `/score`. *(Medium)*
5. Fix `feature_hash` to SHA-256 of canonical JSON (match audit hashing). *(Medium)*

### Phase 2 — SAS access & genuine integration (BLOCKED on credentials)
6. Complete `docs/SAS_VIYA_ACCESS_SETUP.md`; obtain enterprise Viya OAuth or university-issued API access. *(Critical, external)*
7. Validate `viya_rest.py` CAS payloads against real Viya; add contract tests recorded from a real session (sanitized). *(High)*
8. Build SAS↔Postgres model-registry sync or declare SAS Model Manager the single registry. *(High)*

### Phase 3 — Data & scientific ML
9. `docs/DATA_PROVENANCE.md`: establish licensed dataset (PhysioNet MIMIC-IV/eICU credentialed access recommended); regenerate features from it; never claim the current CSV is clinical data. *(Critical)*
10. Patient-level + temporal split; full metric suite (AUROC/AUPRC/Brier/calibration/sens-spec at chosen threshold); class-imbalance strategy; ONNX↔SAS parity test with documented tolerance. *(Critical)*
11. Model card + intended-use + limitations doc. *(High)*

### Phase 4 — Serving & lifecycle
12. Model artifact integrity (sha256 manifest), version from artifact metadata, registry-backed version reporting. *(High)*
13. Explicit, audited fallback taxonomy (already partial — formalize `fallback_reason` enum + metric). *(Medium)*

### Phase 5 — FHIR & clinical workflow
14. Extend FHIR surface: Encounter/Condition/MedicationStatement ingestion, profiles, timezone handling, versioned integration contract doc. *(High)*
15. Dashboard Phase-8 views (queue, timeline, ack workflow, monitoring). *(High)*

### Phase 6 — Security & governance
16. Rate limiting (token bucket per tenant+IP), security headers, CORS allowlist, HTTPS-only `OIDC_JWKS_URL` in production, `DEV_STATIC_TOKEN` startup warning outside `development`. *(Critical)*
17. CI: pip-audit, npm audit, Trivy image scan, SBOM (syft). *(High)*
18. `docs/THREAT_MODEL.md` → `docs/SECURITY_ARCHITECTURE.md` refresh; India DPDP/ABDM/CDSCO assessment doc. *(High)*

### Phase 7 — Reliability & observability
19. XAUTOCLAIM stalled-message recovery, per-message retry→DLQ, graceful shutdown drain, outbox exhaustion → `dlq_events`. *(Critical)*
20. `/metrics` (Prometheus), structured JSON logs, OTel tracing, Grafana dashboard JSON, SLO definitions. *(Critical)*
21. DB migrations (Alembic), backup/restore runbook, DR doc. *(High)*

### Phase 8 — Enterprise product
22. Tenant onboarding API, role management, model-registry API, break-glass flow, audit export, retention job. *(High)*
23. `docs/PRODUCT_REQUIREMENTS.md`, `ENTERPRISE_DEPLOYMENT_GUIDE.md`, `OPERATIONS_RUNBOOK.md`, `COMMERCIAL_READINESS.md`. *(Medium)*

### Phase 9 — Test & perf hardening
24. Contract tests, adversarial suite (already partially present — extend), frontend tests, load test (locust/k6) with documented SLO targets. *(High)*

### Phase 10 — Deployment readiness
25. Staging env, CI deploy pipeline, rollback runbook, production readiness matrix (this doc's successor). *(High)*

## Production readiness matrix (initial)

| Requirement | Status |
|---|---|
| Reproducible, scientifically evaluated ML | **FAIL** — synthetic/unprovenanced data, no patient-level split, SAS trainer broken |
| Genuine SAS Viya integration | **BLOCKED** — interactive OAuth verified on Viya LTS 2026.03; M2M auth + CAS REST scoring unverified; ASTORE contract mismatch (5 vs 4 features) must be resolved |
| Verified dataset provenance/licensing | **FAIL** — `sepsis_features.csv` provenance unknown |
| Validated FHIR interoperability | **NOT VERIFIED** — structural validation only, no spec-conformance test |
| Secure identity & tenant isolation | **PARTIAL** — RLS + OIDC + envelope encryption solid; no rate limiting, no security headers |
| Clinical safety assessment | **FAIL** — no model card, no intended-use doc, arbitrary thresholds |
| Regulatory assessment (India) | **NOT STARTED** — DPDP/ABDM/CDSCO analysis pending |
| Operational monitoring & DR | **FAIL** — no metrics/tracing/alerting, no backup/DR runbook |
| Deployment & integration tests | **PARTIAL** — compose+k8s manifests exist; no staging, no deploy pipeline |
| Complete documentation | **PARTIAL** — architecture/docs exist; this analysis + setup guides added |

*This analysis will be updated at the end of every phase.*
