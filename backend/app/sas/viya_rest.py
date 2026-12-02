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

import time
from typing import Any

import httpx

from app.config import Settings
from app.sas.base import ScoreResult, risk_band


class ViyaRestAdapter:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.model_id = "viya-cas-scoring"
        self._client = httpx.AsyncClient(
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
        actionset. Table names and the scoring action are configuration;
        Phase 2 wires the concrete Sepsis actionset once published in
        Model Manager.
        """
        if not self.settings.sas_viya_user_token:
            raise RuntimeError("SAS_VIYA_USER_TOKEN not configured")

        table = f"APP_{task.upper()}_{int(time.time())}"
        start = time.perf_counter()

        # 1. Upload batch rows as a CAS table (JSON records → table).
        upload = await self._client.post(
            self._cas_url("table", "tableUpsertCas"),
            json={"caslib": "CASUSER", "table": {"name": table}, "replace": True},
        )
        upload.raise_for_status()

        # 2. Invoke the scoring actionset (name configured per deployment).
        score = await self._client.post(
            self._cas_url("astin", "runAstinScore"),
            json={
                "table": {"caslib": "CASUSER", "name": table},
                "outTable": {"caslib": "CASUSER", "name": f"{table}_SCORED"},
            },
        )
        score.raise_for_status()
        latency = (time.perf_counter() - start) * 1000

        # 3. Fetch scores + attribution back.
        fetch = await self._client.get(
            f"{self.settings.sas_cas_http_path}caspg3/tables/CASUSER/{table}_SCORED"
        )
        fetch.raise_for_status()
        records = fetch.json().get("data", [])

        return [
            ScoreResult(
                model_id=self.model_id,
                model_version="viya",
                score=float(r.get("SCORE", r.get("score", 0.0))),
                risk_band=risk_band(float(r.get("SCORE", r.get("score", 0.0)))),
                reason_codes=r.get("REASON_CODES", []) if isinstance(r.get("REASON_CODES"), list) else [],
                latency_ms=round(latency / max(len(records), 1), 3),
            )
            for r in records
        ]

    async def aclose(self) -> None:
        await self._client.aclose()
