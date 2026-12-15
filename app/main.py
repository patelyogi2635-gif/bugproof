import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.auth.controller import CSRF_HEADER, build_oauth_client
from app.auth.routers import router as auth_router
from app.core.config import Settings
from app.core.db import build_engine, migration_head
from app.core.errors import register_error_handlers
from app.core.logging import setup_logging
from app.core.middleware import request_context_middleware, security_headers_middleware
from app.health.routers import router as health_router
from app.publish.routers import router as publish_router
from app.report.routers import router as report_router
from app.repos.controller import build_github_client
from app.repos.routers import router as repo_router
from app.runs.routers import router as runs_router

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
    app.state.oauth_client = build_oauth_client(settings)
    app.state.sse_streams = set()
    app.state.migration_head = await asyncio.to_thread(migration_head)
    app.state.engine = build_engine(settings) if settings.database_url is not None else None
    if app.state.engine is None:
        logger.warning("database_not_configured", extra={"hint": "set BUGPROOF_DATABASE_URL"})
    logger.info(
        "startup",
        extra={
            "version": settings.app_version,
            "github_token_configured": settings.github_token is not None,
            "publish_enabled": settings.publish_enabled,
            "publish_allowed_repos": len(settings.publish_allowed_repos),
            "auth_configured": settings.auth_github_client_id is not None,
            "auth_cookie_secure": settings.auth_cookie_secure,
            "auth_allowed_logins": len(settings.auth_allowed_github_logins),
            "auth_admins": len(settings.auth_admin_github_logins),
            "runs_per_user_per_day": settings.runs_per_user_per_day,
            "runs_global_per_day": settings.runs_global_per_day,
            "workspace_root": str(settings.workspace_root),
            "database_configured": app.state.engine is not None,
            "db_pool_size": settings.db_pool_size,
            "db_max_overflow": settings.db_max_overflow,
            "migration_head": app.state.migration_head,
        },
    )
    try:
        yield
    finally:
        await app.state.github_client.aclose()
        await app.state.oauth_client.aclose()
        if app.state.engine is not None:
            await app.state.engine.dispose()
        logger.info(
            "shutdown", extra={"github_client_closed": True, "oauth_client_closed": True, "db_engine_disposed": True}
        )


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
    setup_logging(settings)
    app = FastAPI(title=settings.app_name, version=settings.app_version, lifespan=lifespan)
    app.state.settings = settings
    register_error_handlers(app)
    if settings.cors_allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_allowed_origins),
            allow_credentials=True,
            allow_methods=["GET", "POST"],
            allow_headers=["Content-Type", CSRF_HEADER, "Last-Event-ID"],
        )
    docs_paths = frozenset(path for path in (app.docs_url, app.redoc_url, app.swagger_ui_oauth2_redirect_url) if path)
    app.add_middleware(security_headers_middleware, docs_paths=docs_paths)
    app.add_middleware(request_context_middleware, max_request_id_length=settings.request_id_max_length)
    app.include_router(health_router, prefix="/health", tags=["health"])
    app.include_router(auth_router, prefix="/auth", tags=["auth"])
    app.include_router(repo_router, prefix="/repos", tags=["repos"])
    app.include_router(runs_router, prefix="/runs", tags=["runs"])
    app.include_router(report_router, prefix="/runs", tags=["report"])
    app.include_router(publish_router, prefix="/runs", tags=["publish"])
    return app
