from fastapi import APIRouter

router = APIRouter(tags=["health"])


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready")
async def ready() -> dict[str, str]:
    from fastapi import HTTPException

    from app.db.pool import get_pool
    from app.db.redis_client import get_redis

    try:
        await get_pool().fetchval("SELECT 1")
        await get_redis().ping()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="dependencies not ready") from exc
    return {"status": "ready"}
