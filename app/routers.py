import logging
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.controller import clone_repo, inspect_repo
from app.model import RepoFetchRequest, RepoInspection, RepoSnapshot, Settings

router = APIRouter()
logger = logging.getLogger(__name__)


def get_settings(request: Request) -> Settings:
    """Return the settings created at startup.

    Args:
        request: Incoming request.

    Returns:
        Application settings.
    """
    return request.app.state.settings


def get_github_client(request: Request) -> httpx.AsyncClient:
    """Return the shared GitHub API client created at startup.

    Args:
        request: Incoming request.

    Returns:
        Shared httpx.AsyncClient.
    """
    return request.app.state.github_client


SettingsDep = Annotated[Settings, Depends(get_settings)]
GitHubClientDep = Annotated[httpx.AsyncClient, Depends(get_github_client)]


@router.post("/inspect", response_model=RepoInspection)
async def inspect_repository(
    body: RepoFetchRequest,
    client: GitHubClientDep,
    settings: SettingsDep,
) -> RepoInspection:
    """Check a repository through the GitHub API without downloading it."""
    return await inspect_repo(client, body.repo_url, body.ref, settings)


@router.post("/fetch", response_model=RepoSnapshot, status_code=status.HTTP_201_CREATED)
async def fetch_repository(
    body: RepoFetchRequest,
    client: GitHubClientDep,
    settings: SettingsDep,
) -> RepoSnapshot:
    """Inspect a repository, then download the pinned commit into a new workspace."""
    inspection = await inspect_repo(client, body.repo_url, body.ref, settings)
    try:
        return await clone_repo(inspection, settings)
    except RuntimeError as exc:
        logger.exception("repo_fetch_failed repo=%s", inspection.metadata.full_name)
        detail = str(exc) or f"Repository download failed ({type(exc).__name__})"
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail) from exc
