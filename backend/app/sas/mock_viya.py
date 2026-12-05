"""SAS Viya mock server — CAS REST v4 + Model Repository simulator.

Runs standalone (`python -m app.sas.mock_viya`, default :8080) or mounted
as an ASGI app in tests. Replicates the endpoints the ViyaRestAdapter
calls so the full Tier-B code path is exercisable with zero SAS licenses.

Endpoints mirrored (CAS REST v4 under the verified ingress prefix):
  GET  /cas-shared-default-http/cas/nodeNames
  POST /cas-shared-default-http/cas/sessions
  PUT  /cas-shared-default-http/cas/sessions/{id}/actions/table.upload
  POST /cas-shared-default-http/cas/sessions/{id}/actions/{set}.{act}
       (table.delete, table.fetch, astore.score)
  DELETE /cas-shared-default-http/cas/sessions/{id}?command=endSession
  GET  /modelRepository/models
  GET  /modelRepository/models/{id}
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.sas.mock import _score_one
from app.sas.base import risk_band

app = FastAPI(title="SAS Viya Mock", version="0.1.0")

# In-memory CAS tables: "caslib.name" -> list of row dicts.
_CAS_TABLES: dict[str, list[dict[str, Any]]] = {}
_SESSIONS: set[str] = set()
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

CAS_PREFIX = "/cas-shared-default-http/cas"


def _qualified(caslib: str, name: str) -> str:
    return name if "." in name else f"{caslib}.{name}"


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "server": "viya-mock"}


@app.get(f"{CAS_PREFIX}/nodeNames")
async def cas_node_names() -> list[str]:
    return ["mock-cas-controller"]


@app.post(f"{CAS_PREFIX}/sessions")
async def create_session() -> dict[str, Any]:
    sid = str(uuid.uuid4())
    _SESSIONS.add(sid)
    # CAS v4 result envelope: {"value": {"session": "<uuid>"}}
    return {"value": {"session": sid}}


@app.delete(f"{CAS_PREFIX}/sessions/{{session_id}}")
async def destroy_session(session_id: str) -> dict[str, Any]:
    _SESSIONS.discard(session_id)
    return {}


@app.put(f"{CAS_PREFIX}/sessions/{{session_id}}/actions/table.upload")
async def table_upload(session_id: str, request: Request) -> dict[str, Any]:
    if session_id not in _SESSIONS:
        return JSONResponse({"status": 1, "log": "unknown session"}, status_code=404)
    params = json.loads(request.headers.get("JSON-Parameters", "{}"))
    caslib = params.get("caslib", "CASUSER")
    # Documented shape: casOut is an object {name, caslib, replace};
    # fileType lives under importOptions. Tolerate flat strings too.
    cas_out = params.get("casOut")
    if isinstance(cas_out, dict):
        name = str(cas_out.get("name", ""))
        caslib = cas_out.get("caslib", caslib)
    else:
        name = str(cas_out or "")
    if "." in name:
        name = name.split(".", 1)[1]
    body = (await request.body()).decode("utf-8")
    rows = list(csv.DictReader(io.StringIO(body)))
    # CSV cells arrive as strings — coerce numerics back.
    for row in rows:
        for k, v in list(row.items()):
            try:
                row[k] = float(v) if "." in v else int(v)
            except (TypeError, ValueError):
                pass
    _CAS_TABLES[_qualified(caslib, name)] = rows
    return {"status": 0, "results": {"value": {"name": name, "nrows": len(rows)}}}


@app.post(f"{CAS_PREFIX}/sessions/{{session_id}}/actions/{{action_name}}")
async def run_action(session_id: str, action_name: str, request: Request) -> dict[str, Any]:
    if session_id not in _SESSIONS:
        return JSONResponse({"status": 1, "log": "unknown session"}, status_code=404)
    args = await request.json()

    if action_name == "table.delete":
        tbl = args.get("table", "")
        _CAS_TABLES.pop(_qualified(args.get("caslib", "CASUSER"), str(tbl)), None)
        return {"status": 0}

    if action_name == "table.fetch":
        caslib = args.get("caslib", "CASUSER")
        tbl = str(args.get("table", ""))
        # Documented table.fetch row limits: `to` = last-row ordinal
        # (default 20), `maxRows` = cap (default 1000).
        to = int(args.get("to", 20) or 20)
        max_rows = int(args.get("maxRows", 1000) or 1000)
        rows = _CAS_TABLES.get(_qualified(caslib, tbl), [])[: min(to, max_rows)]
        # table.fetch returns the table inside results.value
        return {"status": 0, "results": {"value": {"data": rows}}}

    if action_name == "astore.score":
        caslib = args.get("caslib", "CASUSER")
        # Qualified "caslib.name" values pass through _qualified
        # unchanged — never strip the prefix or the wrong caslib is read.
        in_name = str(args.get("table", ""))
        out_name = str(args.get("casOut", ""))
        rows = _CAS_TABLES.get(_qualified(caslib, in_name), [])
        scored_rows: list[dict[str, Any]] = []
        for row in rows:
            feats = {
                str(k).lower(): v
                for k, v in row.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
            score, reasons = _score_one({"features": feats})
            scored_rows.append({
                "SCORE": score,
                # Mirror the SAS export contract so Tier-B callers can
                # read P_SEPSIS_ONSET1 directly off the scoring table.
                "P_SEPSIS_ONSET1": score,
                "P_SEPSIS_ONSET0": round(1.0 - score, 6),
                "RISK_BAND": risk_band(score),
                "REASON_CODES": reasons,
                "PATIENT_TOKEN": row.get("patient_token", "pt-unknown"),
                "ROW_ID": row.get("ROW_ID"),
            })
        _CAS_TABLES[_qualified(caslib, out_name)] = scored_rows
        return {"status": 0, "results": {"value": {"rows": len(scored_rows)}}}

    return JSONResponse({"status": 1, "log": f"unknown action {action_name}"},
                        status_code=404)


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
