import asyncio

from fastapi import FastAPI
from httpx import AsyncClient

from app.core.config import Settings
from app.main import lifespan


async def test_health_returns_ok_and_version(client: AsyncClient, settings: Settings) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": settings.app_version}
    assert response.headers["x-request-id"]


async def test_lifespan_opens_and_closes_shared_resources(app: FastAPI, settings: Settings) -> None:
    async with lifespan(app):
        github_client = app.state.github_client
        assert not github_client.is_closed
        assert isinstance(app.state.clone_slots, asyncio.Semaphore)
        assert settings.workspace_root.is_dir()

    assert github_client.is_closed
