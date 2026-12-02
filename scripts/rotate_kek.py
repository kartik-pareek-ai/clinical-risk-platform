#!/usr/bin/env python3
"""KEK rotation for the local/dev KMS provider.

Re-encrypts every phi_vault row: decrypt with the old KEK ring, encrypt
under the new current KEK, bump kek_version. Run inside the compose
network or with DATABASE_URL pointed at the target Postgres.

Usage:
    NEW_LOCAL_KEK="3:brand-new-32-byte-key-material" \
    LOCAL_KEK_RING="1:oldkey1,2:oldkey2" \
    DATABASE_URL=postgresql://app:***@localhost:5432/clinical_risk \
    python scripts/rotate_kek.py
"""

from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import asyncpg  # noqa: E402

from app.config import Settings  # noqa: E402
from app.security import kms as kms_mod  # noqa: E402


async def main() -> None:
    new_kek = os.environ.get("NEW_LOCAL_KEK")
    if not new_kek:
        sys.exit("NEW_LOCAL_KEK required (format: '<version>:<key-material>')")
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        sys.exit("DATABASE_URL required")

    old_settings = Settings(
        kms_provider="local",
        local_kek=os.environ.get("LOCAL_KEK", "1:dev-only-32-byte-master-key-change-me!!"),
        local_kek_ring=os.environ.get("LOCAL_KEK_RING", ""),
        app_env="development",
    )
    new_settings = Settings(
        kms_provider="local",
        local_kek=new_kek,
        local_kek_ring=os.environ.get("LOCAL_KEK_RING", ""),
        app_env="development",
    )
    old_kms = kms_mod.get_kms(old_settings)
    new_kms = kms_mod.get_kms(new_settings)
    target_version = new_kms.current_kek_version

    conn = await asyncpg.connect(dsn)
    tenants = await conn.fetch("SELECT id FROM tenants")
    rotated = 0
    for t in tenants:
        await conn.execute("SELECT set_config('app.tenant_id', $1, false)", str(t["id"]))
        rows = await conn.fetch(
            "SELECT id, encrypted_payload, kek_version FROM phi_vault WHERE tenant_id = $1",
            t["id"],
        )
        for row in rows:
            plaintext = kms_mod.decrypt_payload(old_kms, bytes(row["encrypted_payload"]))
            envelope, version = kms_mod.encrypt_payload(new_kms, plaintext)
            await conn.execute(
                "UPDATE phi_vault SET encrypted_payload = $2, kek_version = $3 WHERE id = $1",
                row["id"], envelope, version,
            )
            rotated += 1
    await conn.close()
    print(f"Rotated {rotated} vault rows to KEK version {target_version}")
    print("Now retire the old KEK: move it into LOCAL_KEK_RING only if older")
    print("rows still reference it; otherwise remove it entirely.")


if __name__ == "__main__":
    asyncio.run(main())
