"""Tier B — live SAS Viya REST adapter (CAS REST API v4).

VERIFIED against Viya LTS 2026.03 (vfl-033.engage.sas.com):
  - GET  {SAS_CAS_HTTP_PATH}cas/nodeNames            → HTTP 200 w/ Bearer
  - OAuth Bearer interactive token                    → works
  - CAS action `astore.score` exists (SAS Studio)    → works there

TRANSPORT (CAS REST v4, per developer.sas.com/rest-apis/cas-v4):
  POST {prefix}cas/sessions                          → {"value":{"session":id}}
  PUT  {prefix}cas/sessions/{id}/actions/table.upload→ CSV body,
       action args in the JSON-Parameters header
       ({caslib, casOut:{name,caslib,replace}, importOptions:{fileType}})
  POST {prefix}cas/sessions/{id}/actions/{set}.{act} → JSON args
  POST {prefix}cas/sessions/{id}/actions/table.fetch→ scored rows
  POST {prefix}cas/sessions/{id}/actions/table.delete→ cleanup
  DELETE {prefix}cas/sessions/{id}?command=endSession → teardown

STILL UNVERIFIED (documented in docs/SAS_VIYA_ACCESS_SETUP.md):
  - `astore.score` argument names (`rstore`, `table`, `casOut`,
    `copyVars`) — best-guess per CAS action conventions; override via
    SAS_VIYA_ASTORE_NAME / SAS_VIYA_SCORE_EXTRA_ARGS if the tenant
    differs.
  - `table.fetch` result nesting and the `count` parameter name.
  - Service-level (client_credentials) auth — advertised by the OAuth
    discovery doc but no usable client confirmed.
  - `astin/runAstinScore` — confirmed UNAVAILABLE on this tenant;
    defaults now target `astore.score`.

Any transport/action failure propagates to the caller, which returns a
flagged fallback — a mock or failed call is never reported as a real
SAS prediction.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import time
import uuid
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings
from app.sas.base import ScoreResult, risk_band
from app.sas.feature_contract import SEPSIS_TASK

log = logging.getLogger(__name__)

# Output columns probed, in priority order, when a CAS scoring table is
# read back. P_SEPSIS_ONSET1 is the SAS export's event probability and
# is preferred. EM_PROBABILITY is deliberately excluded — it is
# max(p0,p1) ≥ 0.5 by construction and would misreport low-risk
# patients as high-risk if used as the score.
_EVENT_PROB_COLUMNS = (
    "P_SEPSIS_ONSET1",
    "EM_EVENTPROBABILITY",
    "SCORE",
    "score",
)


def validate_viya_base_url(settings: Settings) -> None:
    """Never send the bearer token over cleartext outside dev/test.
    HTTPS is always required in production; http:// is permitted
    only for loopback hosts, and outside production additionally
    for the compose viya-mock service hostname."""
    parsed = urlparse(settings.sas_viya_base_url)
    if parsed.scheme == "https":
        return
    if parsed.scheme != "http":
        raise RuntimeError(
            "SAS_VIYA_BASE_URL must be an http(s) URL"
        )
    if parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
        return
    # dev/test only: the compose viya-mock service name. Any other
    # non-loopback http endpoint requires TLS even in development.
    if not settings.is_production and parsed.hostname == "viya-mock":
        return
    raise RuntimeError(
        "SAS_VIYA_BASE_URL must use https:// in production; "
        "http:// is only permitted for loopback hosts"
    )


def validate_viya_paths(settings: Settings) -> None:
    """CAS/Model-Repository paths are appended to base_url. An
    absolute or network-path value would escape base_url and send
    the bearer token to an arbitrary host — reject anything that
    is not a server-relative path."""
    for attr in ("sas_cas_http_path", "sas_model_repository_path"):
        value = getattr(settings, attr)
        parsed = urlparse(value)
        if parsed.scheme or parsed.netloc or not value.startswith("/"):
            raise RuntimeError(
                f"{attr.upper()} must be a server-relative path "
                "starting with '/' (no scheme or host)"
            )


def event_probability(record: dict[str, Any]) -> float | None:
    """Extract P(event) from a CAS scoring-table row, or None.

    Only finite values in [0, 1] qualify — a NaN or out-of-range column
    must fail closed (score_batch raises → flagged fallback) rather than
    surface as a fabricated low-risk score."""
    for col in _EVENT_PROB_COLUMNS:
        val = record.get(col)
        if val is None:
            continue
        try:
            f = float(val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f) and 0.0 <= f <= 1.0:
            return f
    return None


def _check_cas_response(resp: httpx.Response, what: str) -> None:
    """CAS REST returns HTTP 200 even for some action errors; a
    non-zero top-level `status` in the body means the action failed."""
    resp.raise_for_status()
    try:
        body = resp.json()
    except ValueError:
        return
    status = body.get("status") if isinstance(body, dict) else None
    if status is not None and status not in (0, "0"):
        raise RuntimeError(f"CAS {what} failed: status={status} {str(body)[:200]}")


class ViyaRestAdapter:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.model_id = "viya-cas-scoring"
        validate_viya_base_url(settings)
        validate_viya_paths(settings)
        self._client = client or httpx.AsyncClient(
            base_url=settings.sas_viya_base_url,
            headers={"Authorization": f"Bearer {settings.sas_viya_user_token}"},
            timeout=settings.sas_call_timeout_ms / 1000,
        )

    def _cas(self, path: str) -> str:
        """CAS REST v4 path under the verified ingress prefix."""
        return f"{self.settings.sas_cas_http_path}cas{path}"

    async def health(self) -> bool:
        """Verified probe: GET /cas-shared-default-http/cas/nodeNames."""
        try:
            resp = await self._client.get(self._cas("/nodeNames"))
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    @staticmethod
    def _rows_to_csv(row_payload: list[dict[str, Any]]) -> tuple[str, list[str]]:
        """Serialize upload rows to CSV. Column order: ROW_ID,
        patient_token, then feature columns in first-seen order."""
        feat_cols: list[str] = []
        for row in row_payload:
            for k in row:
                if k not in ("ROW_ID", "patient_token") and k not in feat_cols:
                    feat_cols.append(k)
        cols = ["ROW_ID", "patient_token", *feat_cols]
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        for row in row_payload:
            writer.writerow({c: row.get(c, "") for c in cols})
        return buf.getvalue(), cols

    async def _create_session(self) -> str:
        resp = await self._client.post(self._cas("/sessions"), json={})
        _check_cas_response(resp, "session create")
        body = resp.json()
        # CAS v4 wraps results: {"value": {"session": "<uuid>"}}; accept
        # the documented envelope plus flat id/sessionId for safety.
        value = body.get("value") if isinstance(body, dict) else None
        sid = (
            (value.get("session") or value.get("id"))
            if isinstance(value, dict) else None
        ) or body.get("id") or body.get("sessionId")
        if not isinstance(sid, str) or not sid:
            raise RuntimeError(f"CAS session create returned no id: {str(body)[:200]}")
        return sid

    async def _upload_table(
        self, session_id: str, caslib: str, name: str, csv_text: str
    ) -> None:
        """table.upload: action args ride in the JSON-Parameters header;
        the CSV bytes are the request body (fileType=csv)."""
        params = {
            "caslib": caslib,
            "casOut": {"name": name, "caslib": caslib, "replace": True},
            "importOptions": {"fileType": "csv"},
        }
        resp = await self._client.put(
            self._cas(f"/sessions/{session_id}/actions/table.upload"),
            headers={"JSON-Parameters": json.dumps(params)},
            content=csv_text.encode("utf-8"),
        )
        _check_cas_response(resp, "table.upload")

    async def _run_action(
        self, session_id: str, action: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        resp = await self._client.post(
            self._cas(f"/sessions/{session_id}/actions/{action}"),
            json=args,
        )
        _check_cas_response(resp, action)
        try:
            return resp.json()
        except ValueError:
            return {}

    @staticmethod
    def _extract_rows(node: Any, depth: int = 0) -> list[dict[str, Any]] | None:
        """Find the first list-of-dicts inside a CAS action result.
        table.fetch returns the table inside results.value; the exact
        nesting is unverified, so probe the common keys bounded-depth."""
        if depth > 4 or node is None:
            return None
        if isinstance(node, list):
            return node if all(isinstance(r, dict) for r in node) else None
        if isinstance(node, dict):
            for key in ("data", "rows", "items", "value", "table", "results"):
                found = ViyaRestAdapter._extract_rows(node.get(key), depth + 1)
                if found is not None:
                    return found
        return None

    async def _fetch_rows(
        self, session_id: str, caslib: str, name: str, n_rows: int
    ) -> list[dict[str, Any]]:
        """Read a CAS table back through table.fetch in the owning
        session — CAS REST v4 has no GET /cas/tables/{caslib}/{name}
        data endpoint. `to` is the documented last-row ordinal (default
        20) and `maxRows` the row cap (default 1000); both are set so a
        full batch is always returned."""
        body = await self._run_action(
            session_id, "table.fetch",
            {
                "caslib": caslib,
                "table": f"{caslib}.{name}",
                "to": n_rows,
                "maxRows": n_rows,
            },
        )
        rows = self._extract_rows(body)
        if rows is None:
            raise RuntimeError(
                f"CAS table.fetch for {caslib}.{name} returned no row list: "
                f"{str(body)[:200]}"
            )
        return rows

    async def _drop_table(self, session_id: str, caslib: str, name: str) -> None:
        try:
            await self._run_action(
                session_id, "table.delete",
                {"caslib": caslib, "table": f"{caslib}.{name}"},
            )
        except (httpx.HTTPError, RuntimeError):
            pass

    async def score_batch(
        self, rows: list[dict[str, Any]], task: str = SEPSIS_TASK
    ) -> list[ScoreResult]:
        """Upload a micro-batch to CAS and run the configured scoring
        action (default `astore.score`). Action argument names follow
        CAS conventions but are UNVERIFIED against the live tenant —
        SAS_VIYA_SCORE_EXTRA_ARGS (JSON object) is merged into the
        action args last so operators can correct the payload without
        a code change."""
        if task != SEPSIS_TASK:
            raise ValueError(f"Unsupported scoring task: {task}")
        if not self.settings.sas_viya_user_token:
            raise RuntimeError("SAS_VIYA_USER_TOKEN not configured")

        caslib = self.settings.sas_viya_score_caslib
        table = f"APP_{task.upper()}_{uuid.uuid4().hex[:12]}"
        out_table = f"{table}_SCORED"
        start = time.perf_counter()

        # 1. Upload batch rows as a CAS table (CSV over table.upload).
        # Each row carries a unique ROW_ID so outputs can be correlated
        # 1:1 even when the same patient_token appears twice; passthrough
        # columns are requested via copyVars on the score action.
        row_payload = []
        for i, r in enumerate(rows):
            row: dict[str, Any] = {
                "ROW_ID": str(i),
                "patient_token": r.get("patient_token"),
            }
            feats = r.get("features") or {}
            for k, v in feats.items():
                if k not in row:
                    row[k] = v
            row_payload.append(row)
        csv_text, _ = self._rows_to_csv(row_payload)

        session_id = await self._create_session()
        latency = 0.0
        try:
            await self._upload_table(session_id, caslib, table, csv_text)

            # 2. Invoke the scoring action. `actionset.action` form is
            # required by CAS REST v4 (e.g. "astore.score").
            action = (
                f"{self.settings.sas_viya_score_actionset}."
                f"{self.settings.sas_viya_score_action}"
            )
            args: dict[str, Any] = {
                "table": f"{caslib}.{table}",
                "casOut": f"{caslib}.{out_table}",
                "copyVars": ["ROW_ID", "patient_token"],
            }
            if self.settings.sas_viya_astore_name:
                # astore.score takes the store under `rstore`, not
                # `model` — sending the wrong key leaves the action
                # with no store to evaluate.
                args["rstore"] = self.settings.sas_viya_astore_name
            extra = (self.settings.sas_viya_score_extra_args or "").strip()
            if extra:
                merged = json.loads(extra)
                if not isinstance(merged, dict):
                    raise RuntimeError(
                        "SAS_VIYA_SCORE_EXTRA_ARGS must be a JSON object"
                    )
                args.update(merged)
            await self._run_action(session_id, action, args)
            latency = (time.perf_counter() - start) * 1000

            # 3. Fetch scores + attribution back via table.fetch.
            records = await self._fetch_rows(
                session_id, caslib, out_table, len(rows)
            )
        finally:
            # 4. Cleanup temporary CAS tables + session — the upload
            # holds clinical inputs, so drop it even on failure.
            for name in (table, out_table):
                await self._drop_table(session_id, caslib, name)
            try:
                # CAS v4 requires command=endSession|cancel|terminate;
                # a rejected delete must not hide the scoring result.
                resp = await self._client.delete(
                    self._cas(f"/sessions/{session_id}"),
                    params={"command": "endSession"},
                )
                if resp.status_code >= 400:
                    log.warning(
                        "CAS session cleanup rejected: HTTP %s", resp.status_code
                    )
            except httpx.HTTPError as exc:
                log.warning("CAS session cleanup failed: %s", exc)

        # Pair outputs back to inputs by ROW_ID. Every input must have
        # exactly one matching output — a missing or duplicated ROW_ID
        # means CAS returned incomplete/misaligned results and we must
        # fail the batch rather than assign another patient's score.
        expected = {str(i) for i in range(len(rows))}
        by_row_id: dict[str, dict[str, Any]] = {}
        for rec in records:
            rid = rec.get("ROW_ID")
            if rid is None:
                raise RuntimeError(
                    "CAS scoring output missing ROW_ID passthrough column"
                )
            rid = str(rid)
            if rid in by_row_id:
                raise RuntimeError(f"duplicate ROW_ID in CAS output: {rid}")
            by_row_id[rid] = rec
        missing = expected - by_row_id.keys()
        if missing:
            raise RuntimeError(
                f"CAS scoring returned {len(missing)} missing ROW_ID(s): "
                f"{sorted(missing)[:5]}"
            )
        ordered = [by_row_id[str(i)] for i in range(len(rows))]

        results: list[ScoreResult] = []
        for rec in ordered:
            p1 = event_probability(rec)
            if p1 is None:
                raise RuntimeError(
                    "CAS scoring output has no event-probability column "
                    f"(looked for {', '.join(_EVENT_PROB_COLUMNS)})"
                )
            reasons = rec.get("REASON_CODES", rec.get("reason_codes", []))
            results.append(
                ScoreResult(
                    model_id=self.model_id,
                    model_version=self.settings.sas_viya_model_version or "viya",
                    score=p1,
                    risk_band=risk_band(p1),
                    reason_codes=reasons if isinstance(reasons, list) else [],
                    latency_ms=round(latency / max(len(ordered), 1), 3),
                    outputs={k: v for k, v in rec.items() if k != "ROW_ID"},
                )
            )
        return results

    async def aclose(self) -> None:
        await self._client.aclose()
