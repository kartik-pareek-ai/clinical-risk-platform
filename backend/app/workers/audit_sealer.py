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


async def seal_once() -> int:
    """Seal all tenants' current audit chain heads. Returns rows written."""
    rows = await get_pool().fetch("SELECT * FROM audit_seal_all()")
    return len(rows)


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
            except Exception:
                log.exception("audit seal failed")
            await asyncio.sleep(interval_s)
    finally:
        await close_pool()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_forever())


if __name__ == "__main__":
    main()
