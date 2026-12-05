# Kubernetes deployment — clinical-risk-platform

Kustomize bundle for the full stack: Postgres, Redis, FastAPI (`api`),
outbox `relay`, scoring `worker`, and the React `web` dashboard.

## Layout

| File | Contents |
|---|---|
| `namespace.yaml` | `clinical-risk` namespace |
| `configmap.yaml` | Non-secret env (APP_ENV, hosts, scoring/drift config, OIDC) |
| `secret.example.yaml` | Secret template — **not applied**; create the real Secret out-of-band |
| `data.yaml` | Postgres + Redis Deployments, Services, PVCs, init-script ConfigMap mount |
| `backend.yaml` | api / relay / worker Deployments + api Service + audit-log PVC |
| `frontend.yaml` | web Deployment + Service (unprivileged nginx, port 8080) |
| `networkpolicy.yaml` | Default-deny ingress + minimal allow rules |
| `kustomization.yaml` | Resources, `db-init` ConfigMap generator, image mapping |

## Hardening baseline

- `runAsNonRoot` everywhere; uid/gid: app=1000, postgres=70, redis=999/1000, nginx=101
- `readOnlyRootFilesystem: true` + `emptyDir`/`/tmp` scratch volumes
- `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`, `seccompProfile: RuntimeDefault`
- Liveness (`/health`) + readiness (`/health/ready` → Postgres+Redis) probes on `api`; exec probes on data tier
- Resource requests/limits on every container
- PVCs: `pgdata` (10Gi), `redisdata` (2Gi), `auditlogs` (5Gi — scoring JSONL survives pod replacement)
- Default-deny ingress NetworkPolicy; egress unrestricted (tighten per env)

## Deploy

```bash
# 1. Build & push images (kustomization maps these names):
docker build -f backend/Dockerfile  -t ghcr.io/kartik-pareek-ai/clinical-risk-platform-api:latest .
docker build -f frontend/Dockerfile -t ghcr.io/kartik-pareek-ai/clinical-risk-platform-web:latest frontend/
docker push ghcr.io/kartik-pareek-ai/clinical-risk-platform-api:latest
docker push ghcr.io/kartik-pareek-ai/clinical-risk-platform-web:latest

# 2. Create the namespace, then the secrets Secret
#    (see secret.example.yaml for the full key list):
kubectl apply -f deploy/k8s/namespace.yaml
kubectl -n clinical-risk create secret generic clinical-risk-secrets \
  --from-literal=POSTGRES_PASSWORD=... --from-literal=POSTGRES_APP_PASSWORD=... \
  --from-literal=POSTGRES_AUDIT_PASSWORD=... --from-literal=REDIS_PASSWORD=... \
  --from-literal=PHI_TOKEN_SECRET=... --from-literal=WORK_ENVELOPE_SECRET=... \
  --from-literal=LOCAL_KEK='2:...' --from-literal=SAS_VIYA_USER_TOKEN=...

# 3. Apply:
kubectl apply -k deploy/k8s
kubectl -n clinical-risk rollout status deploy/api
```

First Postgres boot runs `backend/db/init/*` (mounted via the `db-init`
ConfigMap) to create the `app`/`audit_writer`/`phi_reader` roles, the
RLS schema, and the outbox tables.

**Existing databases:** `db/init/*` only runs on first boot. After
upgrading, apply pending migrations in order as the schema owner, e.g.:

```bash
kubectl -n clinical-risk exec deploy/postgres -- \
  psql -U postgres -d clinical_risk \
  -f /docker-entrypoint-initdb.d/../migrations/003_risk_scores_event_dedupe.sql
```

(or run `psql "$OWNER_DATABASE_URL" -f backend/db/migrations/<file>.sql`
from a machine with DB access). The scoring worker refuses to start
until `risk_scores_event_dedupe` exists, so a missed migration stops
consumption rather than silently dropping scores.

## Notes

- **Data tier is single-replica** for self-contained deploys. In
  production, point `POSTGRES_*`/`REDIS_*` at managed services and drop
  `data.yaml`.
- **Tier-B Viya:** set `SAS_VIYA_BASE_URL` + `SAS_VIYA_USER_TOKEN` in
  the Secret (or ConfigMap) — `HOT_PATH_SCORER=auto` activates live CAS
  scoring with automatic ONNX fallback.
- **Audit durability:** the scoring JSONL lives on the `auditlogs` PVC;
  the authoritative Part-11 trail is the Postgres hash-chained
  `audit_log` table.
- **Secrets:** for real clusters use External Secrets Operator, Vault,
  or Sealed Secrets — the single `clinical-risk-secrets` Secret is the
  only coupling point.
