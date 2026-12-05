from fastapi import APIRouter

from app.core.config import SettingsDep
from app.health.model import HealthResponse

router = APIRouter()


@router.get("", response_model=HealthResponse)
async def health(settings: SettingsDep) -> HealthResponse:
    """Liveness check: the process is up and serving requests."""
    return HealthResponse(version=settings.app_version)
