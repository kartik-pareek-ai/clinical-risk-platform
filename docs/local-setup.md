# Local Setup Prerequisites

## Required installs

| Tool | Version | Install |
|---|---|---|
| Docker Desktop | 4.x+ (with Compose v2) | https://www.docker.com/products/docker-desktop |
| Python | 3.12 (backend dev/tests) | `winget install Python.Python.3.12` |
| Node.js | 22 LTS (frontend) | `winget install OpenJS.NodeJS.LTS` |
| Git + GitHub CLI | latest | already installed |

> Python 3.13+ currently lacks prebuilt wheels for `asyncpg`/`pydantic-core`
> on Windows — use **3.12** for local backend work.

## First run

```bash
gh repo clone kartik-pareek-ai/clinical-risk-platform
cd clinical-risk-platform
cp .env.example .env          # edit dev values (all have safe defaults)
docker compose up --build -d
```

Services: `postgres` (RLS roles auto-provisioned), `redis` (Streams, password
required), `api` (:8000), `relay` (outbox→Redis), `worker` (scoring),
`viya-mock` (:8080), `web` (:5173).

Verify:

```bash
curl http://localhost:8000/health
curl http://localhost:8000/health/ready     # probes Postgres + Redis
docker compose logs -f worker relay
```

## Backend tests (no Docker needed)

```bash
cd backend
python -m venv .venv && .venv/Scripts/activate   # Windows
pip install -r requirements-dev.txt
pytest -q                                     # 40+ unit tests
```

## Integration tests (need Postgres and Redis)

```bash
docker compose up -d postgres redis
cd backend
RUN_INTEGRATION_TESTS=1 \
TEST_DATABASE_URL=postgresql://app:change-me-dev-only@localhost:5432/clinical_risk \
pytest tests/integration -q
```

Set `TEST_REDIS_URL` if you use a different Redis password, host, or port
from the local Compose defaults.

CI runs these automatically on every PR.

## Dev OIDC tokens (no external IdP needed)

```bash
python scripts/mint_dev_token.py --init
python scripts/mint_dev_token.py --serve-jwks   # terminal 1: JWKS on :8901
python scripts/mint_dev_token.py --role clinician   # terminal 2: prints JWT
```

Set in `.env`:

```
OIDC_ISSUER=http://localhost:8901
OIDC_JWKS_URL=http://localhost:8901/dev_jwks.json
OIDC_AUDIENCE=clinical-risk-api
```

Paste the JWT into the dashboard's "API token (dev)" field or send it as
`Authorization: Bearer <jwt>`.

## Exercising the full pipeline locally

```bash
# 1. mint token (above)
# 2. submit a FHIR Bundle
curl -X POST http://localhost:8000/api/v1/fhir/ingest \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d @examples/sepsis_bundle.json
# 3. watch the worker score it
docker compose logs -f worker
# 4. read the risk score
curl http://localhost:8000/api/v1/risk -H "Authorization: Bearer $TOKEN"
```

## Model artifact prerequisite (Tier-A scoring)

`models/sepsis_tier_a.onnx` is **gitignored by policy** — model binaries
are produced by the model factory (SAS Model Manager) or the local
baseline trainer, never committed. Before `docker compose build`,
generate it once:

```bash
cd models
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt   # Windows
.venv/Scripts/python export_onnx.py        # writes sepsis_tier_a.onnx
```

The Dockerfile copies only `models/*.onnx` into the image at `/models/`.
**Generate the artifact before the first `docker compose build`** — if
you already built without it, rebuild after generating:
`docker compose build api worker && docker compose up -d`.

Without the artifact the API still starts — `/health` reports
`scoring.tier_a: "unavailable"` and `/api/v1/score` returns 503 rather
than scoring on missing data.

To use a SAS-exported artifact instead, the ONNX graph must have **exactly
one input**: a float32 tensor of shape `[N, 4]` with columns in the order
`["SPO2","SYSTOLIC_BP","TEMPERATURE","WBC"]` (dmcas_scoreinputs.json).
Four separate scalar inputs fail at scoring time — the scorer feeds only
the first graph input. The outputs must include a `[N, 2]` probability
matrix where column 1 is P(SEPSIS_ONSET=1); alternatively, if the graph
has exactly one output, that output may hold a single value per request
row. A graph whose outputs are only separate scalars fails at scoring
time. A 6-feature export is incompatible with scoring. Drop the Viya
`.onnx` at `models/sepsis_tier_a.onnx` before building.

## Switching scoring adapters

| `SCORING_ADAPTER` | Behavior |
|---|---|
| `mock` | deterministic simulator — default dev |
| `viya_rest` | talks to `SAS_VIYA_BASE_URL` (compose `viya-mock` or real Viya) |
| `onnx` | Tier-A hot path; needs `ONNX_SEPSIS_MODEL_PATH` artifact |
