"""Ingest pipeline: validate → tokenize → persist → enqueue → audit.

Runs inside the request path up to the Redis enqueue; scoring happens
asynchronously in the scoring worker. Every mutation is accompanied by a
hash-chained audit event (21 CFR Part 11).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import asyncpg

from app.fhir.validator import ValidatedResource
from app.security import audit as audit_mod
from app.security import kms as kms_mod
from app.config import Settings

STREAM_PREFIX = "ingest"


def stream_name(tenant_id: str) -> str:
    return f"{STREAM_PREFIX}:{tenant_id}"


def dlq_name(tenant_id: str) -> str:
    return f"{STREAM_PREFIX}:{tenant_id}:dlq"


async def persist_bundle(
    conn: asyncpg.Connection,
    settings: Settings,
    tenant_id: str,
    actor: str,
    resources: list[ValidatedResource],
    patient_map: dict[str, str],
) -> dict[str, int]:
    """Insert validated resources idempotently; returns counts."""
    inserted = skipped = 0
    for res in resources:
        token = patient_map.get(res.patient_ref or "")
        if res.resource_type == "Patient" and res.patient_ref:
            token = patient_map.get(res.patient_ref, token)
        # Patient rows store the token as fhir_id — never the raw FHIR id —
        # so analytics rows cannot be linked back to the identity.
        stored_fhir_id = token if (res.resource_type == "Patient" and token) else res.fhir_id
        result = await conn.execute(
            """
            INSERT INTO fhir_resources
                (tenant_id, patient_token, resource_type, fhir_id, version_id,
                 resource_hash, received_at)
            VALUES ($1,$2,$3,$4,$5,$6,now())
            ON CONFLICT (tenant_id, resource_type, fhir_id, version_id) DO NOTHING
            """,
            tenant_id,
            token or "unlinked",
            res.resource_type,
            stored_fhir_id,
            res.version_id or "",
            res.resource_hash,
        )
        if result.endswith("1"):
            inserted += 1
        else:
            skipped += 1
    return {"inserted": inserted, "skipped_duplicates": skipped}


async def store_phi_payload(
    conn: asyncpg.Connection,
    kms: kms_mod.KmsProvider,
    tenant_id: str,
    token: str,
    patient_resource: dict[str, Any],
) -> None:
    """Envelope-encrypt the Patient resource into the PHI vault."""
    plaintext = json.dumps(patient_resource, sort_keys=True).encode()
    # KMS calls are synchronous/blocking — keep them off the event loop.
    envelope, version = await asyncio.to_thread(kms_mod.encrypt_payload, kms, plaintext)
    await conn.execute(
        """
        INSERT INTO phi_vault (tenant_id, patient_token, encrypted_payload, kek_version)
        VALUES ($1,$2,$3,$4)
        ON CONFLICT (tenant_id, patient_token) DO NOTHING
        """,
        tenant_id, token, envelope, version,
    )


async def write_outbox(
    conn: asyncpg.Connection,
    tenant_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> int:
    """Insert an outbox row inside the caller's transaction — the event is
    durably committed atomically with the clinical state it describes."""
    row_id = await conn.fetchval(
        """
        INSERT INTO outbox_events (tenant_id, event_type, payload)
        VALUES ($1,$2,$3::jsonb) RETURNING id
        """,
        tenant_id, event_type, json.dumps(payload),
    )
    return row_id


async def audit_event(
    conn: asyncpg.Connection,
    tenant_id: str,
    actor: str,
    action: str,
    object_ref: str,
    payload: dict[str, Any],
) -> None:
    await audit_mod.append_audit(
        conn,
        audit_mod.AuditEvent(
            tenant_id=tenant_id, actor=actor, action=action,
            object_ref=object_ref, payload=payload,
        ),
    )
