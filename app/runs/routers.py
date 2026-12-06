from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response, status

from app.core.config import SettingsDep
from app.core.db import EngineDep
from app.repos.routers import GitHubClientDep
from app.runs.controller import create_run, get_run_or_404, list_runs
from app.runs.model import RunCreate, RunOut, RunPage, RunStatus

router = APIRouter()


@router.post(
    "",
    response_model=RunOut,
    status_code=status.HTTP_201_CREATED,
    responses={status.HTTP_200_OK: {"model": RunOut, "description": "A recent run of the same commit was reused"}},
)
async def create_run_endpoint(
    body: RunCreate,
    request: Request,
    response: Response,
    engine: EngineDep,
    client: GitHubClientDep,
    settings: SettingsDep,
) -> RunOut:
    """Start a run for a repository commit, or return the recent run of the same commit (idempotent)."""
    run, created = await create_run(engine, client, body, settings)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    response.headers["Location"] = str(request.url_for("get_run_endpoint", run_id=run.id))
    return run


@router.get("", response_model=RunPage)
async def list_runs_endpoint(
    engine: EngineDep,
    settings: SettingsDep,
    limit: Annotated[int | None, Query(description="Page size; the server caps it.")] = None,
    cursor: Annotated[str | None, Query(description="next_cursor from the previous page.")] = None,
    run_status: Annotated[RunStatus | None, Query(alias="status")] = None,
) -> RunPage:
    """List runs newest first, with cursor pagination."""
    return await list_runs(engine, settings, limit, cursor, run_status)


@router.get("/{run_id}", response_model=RunOut)
async def get_run_endpoint(run_id: UUID, engine: EngineDep, settings: SettingsDep) -> RunOut:
    """Get one run."""
    return await get_run_or_404(engine, run_id, settings)
