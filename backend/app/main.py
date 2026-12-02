import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import audit as audit_routes
from app.api import health as health_routes
from app.api import ingest as ingest_routes
from app.api import risk as risk_routes
from app.config import get_settings

logging.basicConfig(level=get_settings().log_level)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Phase 0: connections are lazy; pool init lands with the DB router work.
    yield


app = FastAPI(
    title="Clinical Risk & Patient Deterioration Platform",
    version="0.1.0",
    description="Multi-tenant clinical analytics API (HIPAA/GDPR/21 CFR Part 11 posture).",
    lifespan=lifespan,
)

app.include_router(health_routes.router)
app.include_router(ingest_routes.router, prefix="/api/v1", tags=["ingest"])
app.include_router(risk_routes.router, prefix="/api/v1", tags=["risk"])
app.include_router(audit_routes.router, prefix="/api/v1", tags=["audit"])
