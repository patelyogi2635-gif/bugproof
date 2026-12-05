import asyncio
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, Request, status

from app.core.config import SettingsDep
from app.repos.controller import clone_repo, inspect_repo
from app.repos.model import RepoFetchRequest, RepoInspection, RepoSnapshot

router = APIRouter()


def get_github_client(request: Request) -> httpx.AsyncClient:
    """Return the shared GitHub API client created at startup.

    Args:
        request: Incoming request.

    Returns:
        Shared httpx.AsyncClient.
    """
    return request.app.state.github_client


def get_clone_slots(request: Request) -> asyncio.Semaphore:
    """Return the semaphore that limits concurrent clones, created at startup.

    Args:
        request: Incoming request.

    Returns:
        Shared asyncio.Semaphore.
    """
    return request.app.state.clone_slots


GitHubClientDep = Annotated[httpx.AsyncClient, Depends(get_github_client)]
CloneSlotsDep = Annotated[asyncio.Semaphore, Depends(get_clone_slots)]


@router.post("/inspect", response_model=RepoInspection)
async def inspect_repository(body: RepoFetchRequest, client: GitHubClientDep, settings: SettingsDep) -> RepoInspection:
    """Check a repository through the GitHub API without downloading it."""
    return await inspect_repo(client, body.repo_url, body.ref, settings)


@router.post("/fetch", response_model=RepoSnapshot, status_code=status.HTTP_201_CREATED)
async def fetch_repository(
    body: RepoFetchRequest,
    client: GitHubClientDep,
    settings: SettingsDep,
    slots: CloneSlotsDep,
) -> RepoSnapshot:
    """Inspect a repository, then download the pinned commit into a new workspace."""
    inspection = await inspect_repo(client, body.repo_url, body.ref, settings)
    return await clone_repo(inspection, settings, slots)
