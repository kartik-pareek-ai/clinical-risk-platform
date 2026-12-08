from typing import Any

from fastapi import APIRouter

router = APIRouter(tags=["health"])


@router.get("/health")
async def health() -> dict[str, Any]:
    from pathlib import Path

    from app.config import get_settings

    settings = get_settings()
    # Cheap availability checks only — no scorer/session/client is
    # constructed here (this endpoint is polled by orchestrators).
    tier_b_configured = bool(
        settings.sas_viya_base_url and settings.sas_viya_user_token
    )
    return {
        "status": "ok",
        "scoring": {
            "hot_path": settings.hot_path_scorer,
            "tier_a": (
                "available"
                if Path(settings.onnx_sepsis_model_path).exists()
                else "unavailable"
            ),
            "tier_b": "configured" if tier_b_configured else "unconfigured",
        },
    }


@router.get("/health/ready")
async def ready() -> dict[str, Any]:
    from fastapi import HTTPException

    from app.config import get_settings
    from app.db.pool import get_pool
    from app.db.redis_client import get_redis

    try:
        if get_settings().score_audit_backend == "postgres":
            if not await get_pool().fetchval("SELECT to_regclass('public.score_audit_entries') IS NOT NULL"):
                raise RuntimeError("scoring audit migration required")
        else:
            await get_pool().fetchval("SELECT 1")
        await get_redis().ping()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="dependencies not ready") from exc
    return {"status": "ready"}
