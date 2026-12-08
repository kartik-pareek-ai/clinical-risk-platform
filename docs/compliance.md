# Compliance Mapping

Engineering controls relevant to each regime. Requirements, implementation
and deployment evidence must be independently assessed before sign-off.

## HIPAA Security Rule

| Requirement | Control |
|---|---|
| Access control (§164.312(a)) | OIDC/OAuth2, RBAC, ABAC attributes, RLS, break-glass with expiry |
| Audit controls (§164.312(b)) | Hash-chained append-only audit log; retention policy and enforcement remain open |
| Integrity (§164.312(c)) | sha256 resource hashes, chain-hash audit, TLS 1.3 |
| Transmission (§164.312(e)) | TLS 1.3 at the edge/ingress; AES-256-GCM at rest; service-to-service mTLS planned (Phase 4) — compose dev network is plaintext by design |
| Minimum necessary | Tokenization; analytics plane carries no direct identifiers |

## GDPR

| Requirement | Control |
|---|---|
| Art. 5(1)(c) minimization | PHI confined to encrypted vault; analytics uses tokens |
| Art. 17 erasure | Crypto-shredding: delete vault row + rotate tenant DEK version |
| Art. 28 processors | Subprocessor register in `docs/subprocessors.md` (Phase 4) |
| Art. 32 security | Encryption, RLS, audit trail, breach-detection logging |

## FDA 21 CFR Part 11

| Clause | Control |
|---|---|
| §11.10(a) validation | FHIR structural checks and CI test gates; full profile conformance remains open |
| §11.10(d) limiting access | RBAC + RLS + audited break-glass |
| §11.10(e) audit trail | Hash-chained, time-stamped, append-only `audit_log`; periodic `audit_seals` anchoring |
| §11.10(g) authority checks | Role enforcement on every endpoint |
| Model traceability | `risk_scores` pins `model_id`/`model_version`/`champion_flag` |

## Interoperability

- HL7 FHIR R4 JSON Bundles (Patient, Observation, DiagnosticReport,
  Encounter, MedicationRequest, MedicationStatement, Condition, Procedure,
  DocumentReference)
- Idempotent ingest keyed on `(tenant, resourceType, id, meta.versionId)`
