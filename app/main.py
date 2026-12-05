import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.controller import build_github_client
from app.model import Settings
from app.routers import router as repo_router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("bugproof")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create shared resources once at startup and close them at shutdown.

    Args:
        app: FastAPI application.
    """
    settings = Settings()
    settings.workspace_root = settings.workspace_root.expanduser().resolve()
    settings.workspace_root.mkdir(parents=True, exist_ok=True)
    app.state.settings = settings
    app.state.github_client = build_github_client(settings)
    logger.info(
        "startup github_token_configured=%s workspace_root=%s",
        settings.github_token is not None,
        settings.workspace_root,
    )
    try:
        yield
    finally:
        await app.state.github_client.aclose()
        logger.info("shutdown github_client_closed")


app = FastAPI(title="BugProof", version="0.1.0", lifespan=lifespan)
app.include_router(repo_router, prefix="/repos", tags=["repos"])
