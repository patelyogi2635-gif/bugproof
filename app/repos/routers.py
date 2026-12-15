from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, Request

from app.auth.routers import CurrentUserDep
from app.core.config import SettingsDep
from app.repos.controller import inspect_repo
from app.repos.model import RepoFetchRequest, RepoInspection

router = APIRouter()


def get_github_client(request: Request) -> httpx.AsyncClient:
    """Return the shared GitHub API client created at startup.

    Args:
        request: Incoming request.

    Returns:
        Shared httpx.AsyncClient.
    """
    return request.app.state.github_client


GitHubClientDep = Annotated[httpx.AsyncClient, Depends(get_github_client)]


@router.post("/inspect", response_model=RepoInspection)
async def inspect_repository(
    body: RepoFetchRequest, user: CurrentUserDep, client: GitHubClientDep, settings: SettingsDep
) -> RepoInspection:
    """Check a repository through the GitHub API without downloading it (login required: it spends the server's
    GitHub quota)."""
    return await inspect_repo(client, body.repo_url, body.ref, settings)
