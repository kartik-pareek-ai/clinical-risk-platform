<!-- coderabbit-ai-generated:v1 -->

# Clinical Risk Platform: verification and remaining work

Snapshot checked: main at `c884e6e` (PR #19). [PR #20](https://github.com/kartik-pareek-ai/clinical-risk-platform/pull/20) was open at `9ad00b4`; its backend, frontend, integration and CodeRabbit checks passed on that head. This follow-up starts from that head. The [Phase 0 gap analysis](PRODUCTION_GAP_ANALYSIS.md) is a historical baseline, so its original findings are not all current.

## Confirmed in the repository

| Scope | Evidence and status |
|---|---|
| Foundation to pipeline (#1–#8) | Git history and active FastAPI, RLS, Redis, FHIR, scoring adapters, dashboard, and Compose/Kubernetes files. Local validation uses synthetic data. |
| SAS training, CAS REST and model evaluation (#9–#13) | Training uses a patient-level split and scores a stored model. Python exports and evaluates on the same patient split. CAS v4 adapter and local mock tests exist; SAS training execution and live HTTP scoring remain unverified. |
| Model lifecycle and access (#14–#17) | ONNX byte integrity, model registry, break-glass access, audit chain and audit sealing are in code and covered by tests. Model registry operations do not administer SAS Model Manager. |
| Rate limits and delivery (#18–#20) | Rate limiting, Redis pending reclaim and score deduplication are in main. Outbox exhaustion is implemented in #20; this change also serializes ordinary outbox claims while their lease is active. |
| B6, B9 batching, D7 | Scoreable messages remain pending on transient failure; terminal DLQ and acknowledgement are atomic. Batches fill until the time or count limit. Workers drain in-flight work on SIGTERM. Abrupt termination still relies on reclaim and leases. |
| B7, S10, D2 | Default scoring audit and drift queries use indexed tenant-scoped Postgres. JSONL mode remains available and writes private files on POSIX. The migration runner records checksums and serializes invocations. Legacy audit history needs import. |
| B11, I2, B12 | Sync and async sepsis use the same four measurements. Partial async rows with a supported measurement are explicitly labeled as fallback priors; rows with no supported measurement do not create scores. Dev mock is now version 0.2.0. Readmission is explicitly unsupported in scoring and remains a separate model development task. |
| S2–S4, S7 | Explicit CORS allowlist, response security headers, JWKS URL validation, and startup warning for dev token configuration outside development. Local KMS was already barred in production. |

## External evidence and decisions still needed

| Work | Next required evidence or decision |
|---|---|
| V1/V1a/V2/V4/V5, M7 | Provide access to a Viya tenant and publish a four-input ASTORE (SpO2, systolic BP, Celsius temperature, WBC). Record sanitized CAS upload, score and fetch responses, verify service identity and hosting egress, and compare Viya vs ONNX scores for the same cases. The five-input ASTORE documented in earlier live evidence is incompatible with this code's feature contract. |
| M1, M3–M6, M8, I3, V6, B12 | Provide licensed, governed sepsis data and definitions for temporal validity, protected groups and safety review. Validate calibration, missing inputs, decision curves and clinical alert thresholds. A distinct readmission outcome, cohort, features and trained model are required before routing readmission requests. Current ONNX smoke checks use the repository's synthetic/unverified data. |
| B9 retention and X5 | Approve a retention schedule and legal-hold behavior for each data class, then implement expiry, audit export and recovery under that scope. Hash-chained audit rows cannot be individually deleted without breaking verification. |
| D3 and deployment | The operations runbook covers a logical backup and restore rehearsal. Production PITR, backups, restore objectives, network policy and deployment require the actual hosting environment. |
| Remaining phases 5–10 | FHIR profile conformance and site mappings; vulnerability and image gates, production browser authentication and security review; metrics/tracing/SLOs and alerts; tenant and role administration, clinical workflow and billing; load/adversarial testing; staging and production pipelines; formal clinical, commercial and regulatory assessment are still open. See the historical gap IDs in the Phase 0 analysis for the full backlog. |

The local checks establish software behavior under synthetic inputs. Site-specific production readiness, provider security and clinical validity require separate evidence.
