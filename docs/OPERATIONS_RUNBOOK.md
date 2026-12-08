<!-- coderabbit-ai-generated:v1 -->

# Database upgrades, scoring audit import and recovery

## Upgrade an existing database

1. Verify backup and restore before rolling out. Apply the SQL from the repository checkout as the bootstrap/schema owner, never as the application role. Configure `OWNER_DATABASE_URL` or libpq connection settings privately.
2. Run `python scripts/migrate_db.py` with a compatible `psql` client. Run it a second time to confirm all entries are reported as already applied.
3. Quiesce scoring writers that still use JSONL. To preserve JSONL history, copy each deployment's file from its protected volume and run `python scripts/import_score_audit.py /secure/path/scoring_audit.jsonl` with the backend requirements installed and the application database connection configured. Import is resumable and deduplicates identical records. Invalid lines stop with a line number; keep the source file and investigate a private copy.
4. Start API replicas with `SCORE_AUDIT_BACKEND=postgres` and verify `/health/ready`, `/api/v1/audit/scores` and `/api/v1/drift/sepsis` for a test tenant. The feed and drift will not see legacy records until import completes. `total` now counts eligible database history rather than matching rows in the JSONL tail. Keep the original JSONL protected until reconciliation and sign-off.
5. Roll out workers and confirm ready dependency connections; check relay and scoring logs and follow one synthetic event from ingest to its score or flagged fallback. Workers stop taking new work on SIGTERM and finish an active batch. If termination grace expires, Redis PEL recovery, outbox claim leases and score dedupe cover retries. Normal and DLQ stream publication require operators to retain Redis state.

Fresh systems run `backend/db/init` on first Postgres boot. The ledger can subsequently adopt an already initialized database because the numbered migrations are idempotent. It uses one Postgres session lock. Each existing migration manages its own transaction; if a client disconnects before recording success, the next run reapplies it. Keep published migrations and included SQL unchanged.

### Rollback and safeguards

For an application rollback, keep the additive DB migrations and switch back to the previous image. Legacy JSONL mode (`SCORE_AUDIT_BACKEND=jsonl`) writes and reads the original audit path; records written only to Postgres are not reflected there. Keep both stores and reconcile the gap before resuming writes. Never roll back by dropping score evidence or chain rows. Unfinished outbox rows are retried after their lease passes; copying work items into the live stream bypasses operator reconciliation.

JWKS URLs require HTTPS in staging and production. For independent browser origins, configure `CORS_ALLOWED_ORIGINS` as a JSON list of exact origins; the empty default keeps the standard same-origin frontend setup. The production ingress must also deliver the frontend over HTTPS.

## Logical backup and restore rehearsal

Use separate connection profiles for the source (`clinical_source`) and a disposable restore database (`clinical_restore`). Keep credentials out of command history. Backups contain restricted data; store them with limited access and encryption. Ensure the restore host has the application roles (`app`, `audit_writer`, `phi_reader`) and the trusted schema owner provisioned before restoring.

```bash
umask 077
pg_dump --format=custom --file=clinical-risk.dump "service=clinical_source"
pg_restore --list clinical-risk.dump
pg_restore --exit-on-error --dbname="service=clinical_restore" clinical-risk.dump
```

Restore to an empty database. Run the schema migration check, verify audit chain and row-count reconciliation, run an RLS test as the app role with two test tenants, and exercise readiness and a scoring workflow in an isolated environment. Coordinate recovery of Postgres and Redis with the event watermark: a Postgres dump alone does not retain unacknowledged Redis stream entries, delivery counters, or Redis DLQ markers. Reconcile the outbox and queue before restarting workers after a disaster. For production, choose hosting-provider PITR and tested recovery objectives separately from this rehearsal.

Retention is not enforced by `DATA_RETENTION_DAYS`; the setting does not schedule any deletion. Document approved retention and any legal holds before making destructive changes to backups, data, audit evidence or queue state.
