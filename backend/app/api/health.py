from typing import Any

from fastapi import APIRouter

router = APIRouter(tags=["health"])


@router.get("/health")
async def health() -> dict[str, Any]:
    from app.config import get_settings
    from app.sas.tier_a import TierAScorer

    settings = get_settings()
    # Availability is a path check — the ONNX session stays lazy.
    scorer = TierAScorer(settings.onnx_sepsis_model_path)
    tier_a = "available" if scorer.available else "unavailable"
    return {"status": "ok", "scoring": {"tier_a": tier_a}}


@router.get("/health/ready")
async def ready() -> dict[str, Any]:
    from fastapi import HTTPException

    from app.db.pool import get_pool
    from app.db.redis_client import get_redis

    try:
        await get_pool().fetchval("SELECT 1")
        await get_redis().ping()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="dependencies not ready") from exc
    return {"status": "ready"}
