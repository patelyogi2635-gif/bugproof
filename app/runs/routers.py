from typing import Annotated

from fastapi import APIRouter, Header, Path, Query, Request, Response, status
from fastapi.responses import StreamingResponse

from app.auth.model import QuotaOut
from app.auth.routers import CurrentUserDep, OwnedRunId
from app.core.config import SettingsDep
from app.core.db import EngineDep
from app.repos.routers import GitHubClientDep
from app.runs.controller import (
    create_run,
    ensure_stream_capacity,
    get_quota,
    get_run_baseline,
    get_run_finding,
    get_run_findings,
    get_run_map,
    get_run_or_404,
    list_runs,
    resolve_start_seq,
    stream_run_events,
)
from app.runs.model import (
    BaselineOut,
    FindingDetail,
    FindingPage,
    FindingSource,
    FindingStatus,
    RunCreate,
    RunMapOut,
    RunOut,
    RunPage,
    RunStatus,
)
from app.sandbox.model import TestOutcome
from app.scanners.model import ScanTool, Severity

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
    user: CurrentUserDep,
    engine: EngineDep,
    client: GitHubClientDep,
    settings: SettingsDep,
) -> RunOut:
    """Start a run for a repository commit, or return your recent run of the same commit (idempotent). Counts
    against your daily quota (429 `quota_exceeded` when used up); a reused run does not."""
    run, created = await create_run(engine, client, body, user, settings)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    response.headers["Location"] = str(request.url_for("get_run_endpoint", run_id=run.id))
    return run


@router.get("", response_model=RunPage)
async def list_runs_endpoint(
    user: CurrentUserDep,
    engine: EngineDep,
    settings: SettingsDep,
    limit: Annotated[int | None, Query(description="Page size; the server caps it.")] = None,
    cursor: Annotated[str | None, Query(description="next_cursor from the previous page.")] = None,
    run_status: Annotated[RunStatus | None, Query(alias="status")] = None,
) -> RunPage:
    """List your runs newest first, with cursor pagination (admins see every run)."""
    return await list_runs(engine, settings, limit, cursor, run_status, None if user.is_admin else user.id)


@router.get("/quota", response_model=QuotaOut)
async def get_quota_endpoint(user: CurrentUserDep, engine: EngineDep, settings: SettingsDep) -> QuotaOut:
    """How many runs you started today and how many are left (UTC day)."""
    return await get_quota(engine, user, settings)


@router.get("/{run_id}", response_model=RunOut)
async def get_run_endpoint(run_id: OwnedRunId, engine: EngineDep, settings: SettingsDep) -> RunOut:
    """Get one run."""
    return await get_run_or_404(engine, run_id, settings)


@router.get(
    "/{run_id}/events",
    response_class=StreamingResponse,
    responses={status.HTTP_200_OK: {"content": {"text/event-stream": {}}, "description": "Server-Sent Events"}},
)
async def stream_run_events_endpoint(
    run_id: OwnedRunId,
    user: CurrentUserDep,
    request: Request,
    engine: EngineDep,
    settings: SettingsDep,
    last_event_id: Annotated[str | None, Header(description="Sent by EventSource on reconnect.")] = None,
    after: Annotated[int | None, Query(ge=0, description="Start after this event seq (first connection).")] = None,
) -> StreamingResponse:
    """Stream a run's progress events (SSE); resumes after `Last-Event-ID` and ends when the run is finished."""
    start_seq = resolve_start_seq(last_event_id, after)
    open_streams: set[object] = request.app.state.sse_streams
    ensure_stream_capacity(open_streams, settings, user.id)
    return StreamingResponse(
        stream_run_events(engine, run_id, start_seq, settings, request.is_disconnected, open_streams, user.id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/{run_id}/map", response_model=RunMapOut)
async def get_run_map_endpoint(
    run_id: OwnedRunId,
    engine: EngineDep,
    settings: SettingsDep,
    budget: Annotated[int | None, Query(description="Token budget for `rendered`; the server caps it.")] = None,
) -> RunMapOut:
    """Get the repo map of a finished run, plus a token-budgeted text rendering."""
    return await get_run_map(engine, run_id, budget, settings)


@router.get("/{run_id}/baseline", response_model=BaselineOut)
async def get_run_baseline_endpoint(
    run_id: OwnedRunId,
    engine: EngineDep,
    settings: SettingsDep,
    outcome: Annotated[TestOutcome | None, Query(description="Only test cases with this outcome.")] = None,
) -> BaselineOut:
    """Get the result of running the repository's own tests in the sandbox, before any change."""
    return await get_run_baseline(engine, run_id, outcome, settings)


@router.get("/{run_id}/findings", response_model=FindingPage)
async def get_run_findings_endpoint(
    run_id: OwnedRunId,
    engine: EngineDep,
    settings: SettingsDep,
    limit: Annotated[int | None, Query(description="Page size; the server caps it.")] = None,
    cursor: Annotated[str | None, Query(description="next_cursor from the previous page.")] = None,
    severity: Annotated[Severity | None, Query(description="Only findings of this severity.")] = None,
    tool: Annotated[ScanTool | None, Query(description="Only findings of this scanner.")] = None,
    rule: Annotated[
        str | None, Query(max_length=40, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$", description="Only this rule ID.")
    ] = None,
    source: Annotated[FindingSource | None, Query(description="Only scanner leads or only agent findings.")] = None,
    status_: Annotated[
        FindingStatus | None, Query(alias="status", description="Only this status, for example `confirmed`.")
    ] = None,
) -> FindingPage:
    """List a run's findings: scan leads (most severe first), then the agent's hypotheses. Only `confirmed` findings
    are proven by a failing test."""
    return await get_run_findings(engine, run_id, settings, limit, cursor, severity, tool, rule, source, status_)


@router.get("/{run_id}/findings/{seq}", response_model=FindingDetail)
async def get_run_finding_endpoint(
    run_id: OwnedRunId, seq: Annotated[int, Path(ge=1, le=2_147_483_647)], engine: EngineDep, settings: SettingsDep
) -> FindingDetail:
    """Get one finding with its proof: the generated repro test, its failure output and the cited evidence."""
    return await get_run_finding(engine, run_id, seq, settings)
