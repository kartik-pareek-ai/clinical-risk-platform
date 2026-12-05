import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import audit as audit_routes
from app.api import breakglass as breakglass_routes
from app.api import drift as drift_routes
from app.api import fhir_score as fhir_score_routes
from app.api import health as health_routes
from app.api import ingest as ingest_routes
from app.api import models as models_routes
from app.api import risk as risk_routes
from app.api import score as score_routes
from app.config import get_settings
from app.security.logscrub import install as install_log_scrubber
from app.security.ratelimit import RateLimitMiddleware
from app.db.pool import close_pool, create_pool
from app.db.redis_client import close_redis, create_redis

logging.basicConfig(level=get_settings().log_level)
install_log_scrubber()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    pool_open = redis_open = False
    try:
        await create_pool(settings)
        pool_open = True
        await create_redis(settings)
        redis_open = True
        yield
    finally:
        if redis_open:
            await close_redis()
        if pool_open:
            await close_pool()


app = FastAPI(
    title="Clinical Risk & Patient Deterioration Platform",
    version="0.1.0",
    description="Multi-tenant clinical analytics API (HIPAA/GDPR/21 CFR Part 11 posture).",
    lifespan=lifespan,
)

_settings = get_settings()
if _settings.rate_limit_requests_per_minute > 0:
    app.add_middleware(
        RateLimitMiddleware,
        requests_per_window=_settings.rate_limit_requests_per_minute,
        window_seconds=60.0,
    )

app.include_router(health_routes.router)
app.include_router(ingest_routes.router, prefix="/api/v1", tags=["ingest"])
app.include_router(risk_routes.router, prefix="/api/v1", tags=["risk"])
app.include_router(audit_routes.router, prefix="/api/v1", tags=["audit"])
app.include_router(score_routes.router, prefix="/api/v1", tags=["scoring"])
app.include_router(fhir_score_routes.router, prefix="/api/v1", tags=["scoring"])
app.include_router(drift_routes.router, prefix="/api/v1", tags=["drift"])
app.include_router(models_routes.router, prefix="/api/v1", tags=["models"])
app.include_router(breakglass_routes.router, prefix="/api/v1", tags=["breakglass"])
