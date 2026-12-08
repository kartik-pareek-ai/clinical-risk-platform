"""Drain the active unit of work when the process receives a stop signal."""

import asyncio
import signal
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager

from app.db.pool import close_pool, create_pool
from app.db.redis_client import close_redis, create_redis


@contextmanager
def stop_signals(stop: asyncio.Event):
    loop = asyncio.get_running_loop()
    previous = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.getsignal(sig)
            # signal.signal also supports the Windows dev CLI. The
            # callback only schedules work; it does not run async code.
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


async def wait_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


@asynccontextmanager
async def worker_resources(settings, *, redis: bool = True):
    async with AsyncExitStack() as stack:
        stack.push_async_callback(close_pool)
        await create_pool(settings)
        if redis:
            stack.push_async_callback(close_redis)
            await create_redis(settings)
        yield stack
