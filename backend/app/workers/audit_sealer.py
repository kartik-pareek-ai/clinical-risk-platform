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
from app.db.pool import get_pool
from app.workers.lifecycle import stop_signals, wait_or_stop, worker_resources

log = logging.getLogger("audit_sealer")


RETRY_INTERVAL_S = 300  # failed seals retry in 5 min, not a full interval


async def seal_once() -> int:
    """Seal all tenants' current audit chain heads. Returns rows written."""
    return await get_pool().fetchval("SELECT audit_seal_all()")


async def run_forever(stop: asyncio.Event | None = None) -> None:
    settings = get_settings()
    stop = asyncio.Event() if stop is None else stop
    interval_s = max(settings.audit_seal_interval_hours, 1) * 3600
    log.info("audit sealer started (interval=%dh)", settings.audit_seal_interval_hours)
    async with worker_resources(settings, redis=False):
        while not stop.is_set():
            try:
                n = await seal_once()
                if n:
                    log.info("sealed %d audit chain head(s)", n)
                await wait_or_stop(stop, interval_s)
            except Exception:
                # Retry soon — a missing migration or transient DB error
                # must not leave heads unsealed for a full interval.
                log.exception("audit seal failed; retrying in %ds",
                              RETRY_INTERVAL_S)
                await wait_or_stop(stop, RETRY_INTERVAL_S)


async def _run() -> None:
    stop = asyncio.Event()
    with stop_signals(stop):
        await run_forever(stop)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_run())


if __name__ == "__main__":
    main()
