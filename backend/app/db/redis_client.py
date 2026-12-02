import redis.asyncio as aioredis

from app.config import Settings

_client: aioredis.Redis | None = None


async def create_redis(settings: Settings) -> aioredis.Redis:
    global _client
    _client = aioredis.from_url(settings.redis_dsn, decode_responses=True)
    await _client.ping()
    return _client


async def close_redis() -> None:
    global _client
    if _client:
        await _client.aclose()
        _client = None


def get_redis() -> aioredis.Redis:
    if _client is None:
        raise RuntimeError("Redis client not initialized")
    return _client
