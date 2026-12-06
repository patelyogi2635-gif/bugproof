from fastapi import APIRouter, Request

from app.core.config import SettingsDep
from app.core.db import EngineDep, check_ready
from app.health.model import HealthResponse, ReadinessChecks, ReadinessResponse

router = APIRouter()


@router.get("", response_model=HealthResponse)
async def health(settings: SettingsDep) -> HealthResponse:
    """Liveness check: the process is up and serving requests. Never touches the database."""
    return HealthResponse(version=settings.app_version)


@router.get("/ready", response_model=ReadinessResponse)
async def ready(request: Request, engine: EngineDep, settings: SettingsDep) -> ReadinessResponse:
    """Readiness check: the database answers and its schema matches this version. 503 otherwise."""
    revision = await check_ready(engine, request.app.state.migration_head, settings)
    return ReadinessResponse(checks=ReadinessChecks(schema_revision=revision))
