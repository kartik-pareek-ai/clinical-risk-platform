"""SAS Viya mock server — faithful CAS-REST + Model Repository simulator.

Runs standalone (`python -m app.sas.mock_viya`, default :8080) or mounted
as an ASGI app in tests. Replicates the endpoints the ViyaRestAdapter
calls so the full Tier-B code path is exercisable with zero SAS licenses.

Endpoints mirrored:
  GET  /cas-shared-default-http/caspg3/servers
  POST /cas-shared-default-http/caspg3/actionsets/table/actions/tableUpsertCas
  POST /cas-shared-default-http/caspg3/actionsets/astin/actions/runAstinScore
  GET  /cas-shared-default-http/caspg3/tables/CASUSER/{table}
  GET  /modelRepository/models
  GET  /modelRepository/models/{id}
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.sas.mock import _score_one
from app.sas.base import risk_band

app = FastAPI(title="SAS Viya Mock", version="0.1.0")

# In-memory CAS tables: name -> list of row dicts.
_CAS_TABLES: dict[str, list[dict[str, Any]]] = {}
_MODELS: dict[str, dict[str, Any]] = {
    "sepsis-champion": {
        "id": "sepsis-champion",
        "name": "Sepsis Early Warning — Champion",
        "modelType": "astore",
        "version": "1.0.0",
        "champion": True,
        "task": "sepsis_early_warning",
    },
    "readmission-challenger": {
        "id": "readmission-challenger",
        "name": "30-Day Readmission — Challenger",
        "modelType": "astore",
        "version": "0.1.0",
        "champion": False,
        "task": "readmission_30d",
    },
}

CAS_PREFIX = "/cas-shared-default-http/caspg3"


def _table_name(body: dict[str, Any], *keys: str) -> str:
    node: Any = body
    for k in keys:
        node = (node or {}).get(k) or {}
    return node.get("name", f"TBL_{int(time.time())}")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "server": "viya-mock"}


@app.get(f"{CAS_PREFIX}/servers")
async def cas_servers() -> dict[str, Any]:
    return {"servers": [{"id": "cas-01", "name": "mock-cas", "state": "up"}]}


@app.post(f"{CAS_PREFIX}/actionsets/table/actions/tableUpsertCas")
async def table_upsert(request: Request) -> dict[str, Any]:
    body = await request.json()
    name = _table_name(body, "table")
    rows = body.get("rows") or []
    _CAS_TABLES[name] = list(rows)
    return {"nrows": len(rows), "name": name}


@app.post(f"{CAS_PREFIX}/actionsets/astin/actions/runAstinScore")
async def run_astin_score(request: Request) -> dict[str, Any]:
    body = await request.json()
    in_table = _table_name(body, "table")
    out_table = _table_name(body, "outTable")
    rows = _CAS_TABLES.get(in_table, [])

    # The adapter may also pass feature rows inline (mock contract).
    inline = body.get("features") or body.get("rows")
    scored_rows: list[dict[str, Any]] = []
    if inline:
        rows_iter = [{"features": f} if not isinstance(f, dict) or "features" not in f else f for f in inline]
    else:
        rows_iter = rows
    for row in rows_iter:
        feats = row.get("features")
        if feats is None and isinstance(row, dict):
            # Columnar upload: feature values arrive as top-level CAS
            # columns (possibly SAS-style uppercase names) alongside
            # ROW_ID/patient_token passthrough fields.
            feats = {
                str(k).lower(): v
                for k, v in row.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
        score, reasons = _score_one({"features": feats or {}})
        scored_rows.append({
            "SCORE": score,
            # Mirror the SAS export contract so Tier-B callers can read
            # P_SEPSIS_ONSET1 directly off the scoring table.
            "P_SEPSIS_ONSET1": score,
            "P_SEPSIS_ONSET0": round(1.0 - score, 6),
            "RISK_BAND": risk_band(score),
            "REASON_CODES": reasons,
            "PATIENT_TOKEN": row.get("patient_token", row.get("PATIENT_TOKEN", "pt-unknown")),
            "ROW_ID": row.get("ROW_ID"),
        })
    _CAS_TABLES[out_table] = scored_rows
    return {"status": "completed", "outTable": out_table, "rows": len(scored_rows)}


@app.get(f"{CAS_PREFIX}/tables/CASUSER/{{table_name}}")
async def get_table(table_name: str) -> dict[str, Any]:
    rows = _CAS_TABLES.get(table_name, [])
    return {"data": rows, "rowCount": len(rows), "name": table_name}


@app.delete(f"{CAS_PREFIX}/tables/CASUSER/{{table_name}}")
async def drop_table(table_name: str) -> dict[str, Any]:
    _CAS_TABLES.pop(table_name, None)
    return {"status": "dropped", "name": table_name}


@app.get("/modelRepository/models")
async def list_models() -> dict[str, Any]:
    return {"models": list(_MODELS.values()), "count": len(_MODELS)}


@app.get("/modelRepository/models/{model_id}")
async def get_model(model_id: str) -> JSONResponse:
    model = _MODELS.get(model_id)
    if model is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(model)


def main() -> None:
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
