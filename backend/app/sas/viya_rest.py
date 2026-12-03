"""Tier B — live SAS Viya REST adapter.

Targets CAS over `cas-shared-default-http` and the Model Repository API,
authenticated with an interactive user Bearer token (Viya for Learners
restricts service-account client_credentials and binary CAS port 5570).

The adapter is deliberately thin: it wraps CAS REST actions
(`/cas-actions/`), so any published scoring model (ASTORE or otherwise)
registered in the CAS library can be invoked by name. Token refresh and
circuit breaking live in the caller.
"""

from __future__ import annotations

import math
import time
import uuid
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings
from app.sas.base import ScoreResult, risk_band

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

    def _cas_url(self, action_set: str, action: str) -> str:
        return (
            f"{self.settings.sas_cas_http_path}caspg3/actionsets/{action_set}"
            f"/actions/{action}"
        )

    async def health(self) -> bool:
        try:
            resp = await self._client.get(f"{self.settings.sas_cas_http_path}caspg3/servers")
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    async def score_batch(
        self, rows: list[dict[str, Any]], task: str = "sepsis_early_warning"
    ) -> list[ScoreResult]:
        """Publish a micro-batch to CAS and run the registered scoring
        actionset. The scoring actionset/action and CAS library are
        configuration so a published ASTORE/ModelStore score can be
        invoked by name once it exists in Model Manager.
        """
        if not self.settings.sas_viya_user_token:
            raise RuntimeError("SAS_VIYA_USER_TOKEN not configured")

        caslib = self.settings.sas_viya_score_caslib
        table = f"APP_{task.upper()}_{uuid.uuid4().hex[:12]}"
        start = time.perf_counter()

        # 1. Upload batch rows as a CAS table. Each row carries a unique
        # ROW_ID so outputs can be correlated 1:1 even when the same
        # patient_token appears twice with different features. ASTORE
        # scoring preserves passthrough columns, so ROW_ID survives.
        # Feature values are flattened to top-level columns — real CAS
        # tables are columnar and cannot store a nested "features" dict.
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
        upload = await self._client.post(
            self._cas_url("table", "tableUpsertCas"),
            json={
                "caslib": caslib,
                "table": {"name": table},
                "replace": True,
                "rows": row_payload,
            },
        )
        upload.raise_for_status()

        latency = 0.0
        try:
            # 2. Invoke the scoring actionset (ASTORE/ModelStore published
            # model). SAS_VIYA_ASTORE_NAME pins a specific artifact when set.
            score_body: dict[str, Any] = {
                "table": {"caslib": caslib, "name": table},
                "outTable": {"caslib": caslib, "name": f"{table}_SCORED"},
                "rowCount": len(rows),
            }
            if self.settings.sas_viya_astore_name:
                score_body["model"] = self.settings.sas_viya_astore_name
            score = await self._client.post(
                self._cas_url(
                    self.settings.sas_viya_score_actionset,
                    self.settings.sas_viya_score_action,
                ),
                json=score_body,
            )
            score.raise_for_status()
            latency = (time.perf_counter() - start) * 1000

            # 3. Fetch scores + attribution back.
            fetch = await self._client.get(
                f"{self.settings.sas_cas_http_path}caspg3/tables/{caslib}/{table}_SCORED"
            )
            fetch.raise_for_status()
            records = fetch.json().get("data", [])
        finally:
            # 4. Cleanup temporary CAS tables — the upload holds clinical
            # inputs, so drop it even when scoring/fetch fails.
            for name in (table, f"{table}_SCORED"):
                try:
                    await self._client.delete(
                        f"{self.settings.sas_cas_http_path}caspg3/tables/{caslib}/{name}"
                    )
                except httpx.HTTPError:
                    pass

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
