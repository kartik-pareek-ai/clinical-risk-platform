"""Audit sealer — periodically anchors each tenant's audit_log chain
head into audit_seals.

Runs as its own process (`python -m app.workers.audit_sealer`). Seals
immediately at startup, then every `audit_seal_interval_hours`. The
`audit_seal_all()` SECURITY DEFINER function only writes seals for
heads newer than the last seal, so restarts and overlapping replicas
are safe — worst case is a duplicate-free no-op.
"""

from __future__ import annotations

import asyncio
import logging

from app.config import get_settings
from app.db.pool import close_pool, create_pool, get_pool

log = logging.getLogger("audit_sealer")


RETRY_INTERVAL_S = 300  # failed seals retry in 5 min, not a full interval


async def seal_once() -> int:
    """Seal all tenants' current audit chain heads. Returns rows written."""
    return await get_pool().fetchval("SELECT audit_seal_all()")


async def run_forever() -> None:
    settings = get_settings()
    await create_pool(settings)
    interval_s = max(settings.audit_seal_interval_hours, 1) * 3600
    log.info("audit sealer started (interval=%dh)", settings.audit_seal_interval_hours)
    try:
        while True:
            try:
                n = await seal_once()
                if n:
                    log.info("sealed %d audit chain head(s)", n)
                await asyncio.sleep(interval_s)
            except Exception:
                # Retry soon — a missing migration or transient DB error
                # must not leave heads unsealed for a full interval.
                log.exception("audit seal failed; retrying in %ds",
                              RETRY_INTERVAL_S)
                await asyncio.sleep(RETRY_INTERVAL_S)
    finally:
        await close_pool()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_forever())


if __name__ == "__main__":
    main()
