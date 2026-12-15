from typing import Annotated

from fastapi import APIRouter, Body, Response, status

from app.auth.routers import CurrentUserDep, OwnedRunId
from app.core.config import SettingsDep
from app.core.db import EngineDep
from app.publish.controller import approve_run, get_run_publication, reject_run
from app.publish.model import PublicationOut, RejectBody
from app.runs.model import RunOut

router = APIRouter()


@router.post(
    "/{run_id}/approve",
    response_model=PublicationOut,
    status_code=status.HTTP_202_ACCEPTED,
    responses={status.HTTP_200_OK: {"model": PublicationOut, "description": "Already publishing or published"}},
)
async def approve_run_endpoint(
    run_id: OwnedRunId, user: CurrentUserDep, response: Response, engine: EngineDep, settings: SettingsDep
) -> PublicationOut:
    """Approve your run's fixes: the worker then pushes `bugproof/<run-id>` and opens a draft pull request.
    Approving again returns the same publication. Needs the `X-CSRF-Token` header."""
    publication, queued = await approve_run(engine, run_id, user, settings)
    response.status_code = status.HTTP_202_ACCEPTED if queued else status.HTTP_200_OK
    return publication


@router.post("/{run_id}/reject", response_model=RunOut)
async def reject_run_endpoint(
    run_id: OwnedRunId,
    user: CurrentUserDep,
    engine: EngineDep,
    settings: SettingsDep,
    body: Annotated[RejectBody | None, Body()] = None,
) -> RunOut:
    """Reject your run's fixes: nothing is published and the run ends `rejected`. Needs the `X-CSRF-Token`
    header."""
    return await reject_run(engine, run_id, user, body.reason if body else None, settings)


@router.get("/{run_id}/publication", response_model=PublicationOut)
async def get_run_publication_endpoint(run_id: OwnedRunId, engine: EngineDep, settings: SettingsDep) -> PublicationOut:
    """Get the publish job of an approved run: status, branch, commit and draft pull request."""
    return await get_run_publication(engine, run_id, settings)
