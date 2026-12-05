import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.config import Settings
from app.core.errors import register_error_handlers
from app.core.logging import setup_logging
from app.core.middleware import request_context_middleware
from app.health.routers import router as health_router
from app.repos.controller import build_github_client
from app.repos.routers import router as repo_router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create shared resources once at startup and close them at shutdown.

    Args:
        app: FastAPI application whose ``state.settings`` was set by create_app.
    """
    settings: Settings = app.state.settings
    await asyncio.to_thread(settings.workspace_root.mkdir, parents=True, exist_ok=True)
    app.state.github_client = build_github_client(settings)
    app.state.clone_slots = asyncio.Semaphore(settings.max_concurrent_clones)
    logger.info(
        "startup",
        extra={
            "version": settings.app_version,
            "github_token_configured": settings.github_token is not None,
            "workspace_root": str(settings.workspace_root),
            "max_concurrent_clones": settings.max_concurrent_clones,
        },
    )
    try:
        yield
    finally:
        await app.state.github_client.aclose()
        logger.info("shutdown", extra={"github_client_closed": True})


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI application.

    Args:
        settings: Settings to use; loaded from the environment and .env when omitted.

    Returns:
        Configured FastAPI application.

    Raises:
        pydantic.ValidationError: When a setting is invalid, so a bad config fails at startup.
    """
    settings = settings or Settings()
    setup_logging(settings.log_level)
    app = FastAPI(title=settings.app_name, version=settings.app_version, lifespan=lifespan)
    app.state.settings = settings
    register_error_handlers(app)
    app.add_middleware(request_context_middleware, max_request_id_length=settings.request_id_max_length)
    app.include_router(health_router, prefix="/health", tags=["health"])
    app.include_router(repo_router, prefix="/repos", tags=["repos"])
    return app


app = create_app()
