"""Unit tests for the break-glass grant/re-identify API.

Fake asyncpg conn + monkeypatched KMS — no live Postgres or KMS needed.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import breakglass as bg
from app.auth.oidc import Principal, get_principal
from app.security import kms as kms_mod


class FakeConn:
    def __init__(self):
        self.statements: list[tuple[str, tuple]] = []
        self.fetchrow_queue: list[Any] = []
        self.fetch_rows: list[dict[str, Any]] = []

    async def execute(self, sql, *args):
        self.statements.append((sql, args))
        return "OK"

    async def fetch(self, sql, *args):
        self.statements.append((sql, args))
        return self.fetch_rows

    async def fetchrow(self, sql, *args):
        self.statements.append((sql, args))
        return self.fetchrow_queue.pop(0) if self.fetchrow_queue else None

    async def fetchval(self, sql, *args):
        self.statements.append((sql, args))
        return "cd" * 32


def _grant_row():
    return {
        "id": "grant-1",
        "patient_token": "pt-abc12345",
        "justification": "emergency consult needed",
        "expires_at": datetime(2030, 1, 1, tzinfo=timezone.utc),
        "created_at": datetime(2029, 12, 31, tzinfo=timezone.utc),
    }


@pytest.fixture
def harness(monkeypatch):
    conn = FakeConn()

    @asynccontextmanager
    async def fake_tenant_conn(tenant_id):
        yield conn

    monkeypatch.setattr(bg, "tenant_conn", fake_tenant_conn)
    monkeypatch.setattr(kms_mod, "get_kms", lambda s: object())
    monkeypatch.setattr(
        kms_mod, "decrypt_payload",
        lambda kms, blob: json.dumps({"resourceType": "Patient", "id": "p1"}).encode(),
    )

    app = FastAPI()
    app.include_router(bg.router, prefix="/api/v1")

    def make_client(role="breakglass", sub="dr-1"):
        principal = Principal(
            sub=sub, tenant_id="t-1", role=role,
            attributes={}, mfa_verified=True,
        )
        app.dependency_overrides[get_principal] = lambda: principal
        return TestClient(app)

    return conn, make_client


def _grant_payload(**over):
    body = {
        "patient_token": "pt-abc12345",
        "justification": "rapid response consult required",
        "ttl_minutes": 30,
    }
    body.update(over)
    return body


def test_create_grant_inserts_and_audits(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [_grant_row()]
    resp = make_client().post("/api/v1/breakglass/grants", json=_grant_payload())
    assert resp.status_code == 201
    body = resp.json()
    assert body["id"] == "grant-1"
    sql, args = conn.statements[0]
    assert "INSERT INTO breakglass_grants" in sql
    assert args[1:3] == ("dr-1", "pt-abc12345")
    assert any("audit_append" in s for s, _ in conn.statements)


def test_create_grant_rejects_short_justification(harness):
    _, make_client = harness
    resp = make_client().post(
        "/api/v1/breakglass/grants",
        json=_grant_payload(justification="because"),
    )
    assert resp.status_code == 422


def test_create_grant_rejects_oversized_ttl(harness):
    _, make_client = harness
    resp = make_client().post(
        "/api/v1/breakglass/grants",
        json=_grant_payload(ttl_minutes=99999),
    )
    assert resp.status_code == 422


def test_create_grant_requires_breakglass_or_admin(harness):
    _, make_client = harness
    assert make_client(role="clinician").post(
        "/api/v1/breakglass/grants", json=_grant_payload()
    ).status_code == 403


def test_reidentify_without_grant_403(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [None]  # no active grant
    resp = make_client().post(
        "/api/v1/breakglass/reidentify",
        json={"patient_token": "pt-abc12345"},
    )
    assert resp.status_code == 403


def test_reidentify_decrypts_with_grant(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [
        {"id": "grant-1", "expires_at": datetime(2030, 1, 1, tzinfo=timezone.utc)},
        {"encrypted_payload": b"\x01\x00\x00env", "kek_version": 1},
    ]
    resp = make_client().post(
        "/api/v1/breakglass/reidentify",
        json={"patient_token": "pt-abc12345"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["patient"]["resourceType"] == "Patient"
    assert body["grant_id"] == "grant-1"
    # grant lookup is actor-scoped
    grant_sql, grant_args = conn.statements[0]
    assert "actor_sub = $2" in grant_sql
    assert grant_args[1] == "dr-1"
    # phi.reidentify audit event recorded
    audit_sqls = [s for s, _ in conn.statements if "audit_append" in s]
    assert len(audit_sqls) == 1


def test_reidentify_grant_not_transferable(harness):
    """A grant held by dr-1 must not authorize dr-2 — the lookup binds
    actor_sub = principal.sub."""
    conn, make_client = harness
    conn.fetchrow_queue = [None]
    resp = make_client(role="breakglass", sub="dr-2").post(
        "/api/v1/breakglass/reidentify",
        json={"patient_token": "pt-abc12345"},
    )
    assert resp.status_code == 403
    assert conn.statements[0][1][1] == "dr-2"


def test_reidentify_missing_vault_404(harness):
    conn, make_client = harness
    conn.fetchrow_queue = [
        {"id": "grant-1", "expires_at": datetime(2030, 1, 1, tzinfo=timezone.utc)},
        None,  # no vault row
    ]
    resp = make_client().post(
        "/api/v1/breakglass/reidentify",
        json={"patient_token": "pt-abc12345"},
    )
    assert resp.status_code == 404


def test_list_grants_admin_only(harness):
    conn, make_client = harness
    conn.fetch_rows = [{"id": "g1"}]
    assert make_client(role="admin").get("/api/v1/breakglass/grants").status_code == 200
    assert make_client(role="clinician").get("/api/v1/breakglass/grants").status_code == 403
