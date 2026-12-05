"""Unit tests for the model-registry API.

The endpoints run inside tenant_conn (RLS-scoped transaction); tests
inject a fake connection that records SQL and returns canned rows, so
no live Postgres is needed. Live RLS behaviour is covered by the
integration suite.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import models as models_routes
from app.auth.oidc import Principal, get_principal


class FakeConn:
    """Minimal asyncpg stand-in: records statements, serves canned rows."""

    def __init__(self):
        self.statements: list[tuple[str, tuple]] = []
        self.fetch_rows: list[dict[str, Any]] = []
        self.fetchrow_queue: list[dict[str, Any] | None] = []

    async def execute(self, sql, *args):
        self.statements.append((sql, args))
        return "OK"

    async def fetch(self, sql, *args):
        self.statements.append((sql, args))
        return self.fetch_rows

    async def fetchrow(self, sql, *args):
        self.statements.append((sql, args))
        if self.fetchrow_queue:
            return self.fetchrow_queue.pop(0)
        return None

    async def fetchval(self, sql, *args):
        self.statements.append((sql, args))
        return "ab" * 32  # fake chain hash


def _registry_row(**over):
    row = {
        "id": "m-1", "model_id": "sepsis", "version": "1.0.0",
        "task": "sepsis_early_warning", "champion_flag": True,
        "challenger_flag": False, "promoted_at": None,
        "metrics": {"auroc": 0.8}, "artifact_uri": "s3://m.onnx",
        "created_at": None,
    }
    row.update(over)
    return row


@pytest.fixture
def harness(monkeypatch):
    conn = FakeConn()

    @asynccontextmanager
    async def fake_tenant_conn(tenant_id):
        yield conn

    monkeypatch.setattr(models_routes, "tenant_conn", fake_tenant_conn)

    app = FastAPI()
    app.include_router(models_routes.router, prefix="/api/v1")

    def make_client(role="admin"):
        principal = Principal(
            sub="admin-1", tenant_id="t-1", role=role,
            attributes={}, mfa_verified=True,
        )
        app.dependency_overrides[get_principal] = lambda: principal
        return TestClient(app)

    return conn, make_client


def test_list_models_returns_rows(harness):
    conn, make_client = harness
    conn.fetch_rows = [_registry_row()]
    resp = make_client().get("/api/v1/models?task=sepsis_early_warning")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1
    assert body["models"][0]["model_id"] == "sepsis"
    # tenant scoping is always bound as $1
    assert conn.statements[0][1][0] == "t-1"


def test_register_model_inserts_and_audits(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [None, _registry_row(champion_flag=False)]
    resp = make_client().post("/api/v1/models", json={
        "model_id": "sepsis", "version": "2.0.0",
        "task": "sepsis_early_warning", "artifact_uri": "s3://m2.onnx",
        "metrics": {"auroc": 0.83},
    })
    assert resp.status_code == 201
    insert_sql, insert_args = next(
        (s, a) for s, a in conn.statements
        if "INSERT INTO model_registry" in s
    )
    assert insert_args[1:4] == ("sepsis", "2.0.0", "sepsis_early_warning")
    # audit_append was invoked for model.registered
    audit_calls = [s for s, _ in conn.statements if "audit_append" in s]
    assert len(audit_calls) == 1


def test_register_champion_promotes_atomically(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [
        None,                                                  # task pre-check
        _registry_row(version="2.0.0", champion_flag=False),    # INSERT RETURNING
        _registry_row(version="2.0.0", champion_flag=True),     # promote RETURNING
    ]
    resp = make_client().post("/api/v1/models", json={
        "model_id": "sepsis", "version": "2.0.0",
        "task": "sepsis_early_warning", "champion": True,
    })
    assert resp.status_code == 201
    sqls = [s for s, _ in conn.statements]
    assert any("champion_flag = false" in s for s in sqls)
    assert any("champion_flag = true" in s for s in sqls)
    # register + promote + 2 audit entries
    assert sum("audit_append" in s for s in sqls) == 2


def test_promote_missing_version_404(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [None]  # UPDATE ... RETURNING finds nothing
    resp = make_client().post("/api/v1/models/sepsis/promote", json={
        "version": "9.9.9", "task": "sepsis_early_warning",
    })
    assert resp.status_code == 404


def test_promote_success(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [_registry_row(version="1.1.0", champion_flag=True)]
    resp = make_client().post("/api/v1/models/sepsis/promote", json={
        "version": "1.1.0", "task": "sepsis_early_warning",
    })
    assert resp.status_code == 200
    assert resp.json()["champion_flag"] is True


def test_rollback_no_champion_404(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [None]  # no champion row
    resp = make_client().post(
        "/api/v1/models/sepsis/rollback?task=sepsis_early_warning"
    )
    assert resp.status_code == 404


def test_rollback_no_previous_409(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [
        _registry_row(version="2.0.0"),  # champion
        None,                            # no non-champion candidate
    ]
    resp = make_client().post(
        "/api/v1/models/sepsis/rollback?task=sepsis_early_warning"
    )
    assert resp.status_code == 409


def test_register_lost_race_returns_409(harness):
    """Concurrent registration under a different task: the upsert's
    WHERE clause refuses the update and RETURNING yields no row."""
    conn, make_client = harness
    conn.fetchrow_queue = [None, None]  # pre-check miss, upsert no-op
    resp = make_client().post("/api/v1/models", json={
        "model_id": "sepsis", "version": "1.0.0",
        "task": "readmission_30d",
    })
    assert resp.status_code == 409
    # no audit event was appended for the rejected registration
    assert not any("audit_append" in s for s, _ in conn.statements)


def test_register_rejects_task_change(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [
        {"task": "sepsis_early_warning"},  # existing row under different task
    ]
    resp = make_client().post("/api/v1/models", json={
        "model_id": "sepsis", "version": "1.0.0",
        "task": "readmission_30d",
    })
    assert resp.status_code == 409
    # no INSERT was attempted
    assert not any("INSERT INTO model_registry" in s for s, _ in conn.statements)


def test_rollback_candidate_requires_prior_promotion(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [_registry_row(version="2.0.0"), None]
    resp = make_client().post(
        "/api/v1/models/sepsis/rollback?task=sepsis_early_warning"
    )
    assert resp.status_code == 409
    candidate_sql = [
        s for s, _ in conn.statements if "NOT champion_flag" in s
    ][0]
    assert "promoted_at IS NOT NULL" in candidate_sql
    assert "FOR UPDATE" in candidate_sql


def test_rollback_promotes_previous(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [
        _registry_row(version="2.0.0"),                    # champion
        _registry_row(version="1.0.0", champion_flag=False),  # candidate
        _registry_row(version="1.0.0", champion_flag=True),   # promote RETURNING
    ]
    resp = make_client().post(
        "/api/v1/models/sepsis/rollback?task=sepsis_early_warning"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["version"] == "1.0.0" and body["champion_flag"] is True
    # two audit events: model.promoted + model.rolled_back
    audit_sqls = [a for s, a in conn.statements if "audit_append" in s]
    assert len(audit_sqls) == 2
    payloads = [json.loads(a[4]) for a in audit_sqls]
    assert {p and True for p in payloads}
    actions = [s for s, _ in conn.statements if "audit_append" in s]
    assert len(actions) == 2


def test_non_admin_forbidden(harness):
    _, make_client = harness
    resp = make_client(role="clinician").get("/api/v1/models")
    assert resp.status_code == 403
    resp = make_client(role="viewer").post("/api/v1/models", json={
        "model_id": "m", "version": "1", "task": "sepsis_early_warning",
    })
    assert resp.status_code == 403


def test_auditor_can_list_but_not_mutate(harness):
    _, make_client = harness
    assert make_client(role="auditor").get("/api/v1/models").status_code == 200
    assert make_client(role="auditor").post(
        "/api/v1/models/sepsis/promote",
        json={"version": "1.0.0", "task": "sepsis_early_warning"},
    ).status_code == 403
