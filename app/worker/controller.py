import asyncio
import logging
import os
import random
import re
import socket
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.agent.controller import resume_state, run_agent_phase, summarize
from app.agent.model import (
    AgentContext,
    AgentPhase,
    AgentStore,
    AgentSummary,
    FixResult,
    FixStatus,
    HypothesisRecord,
    Verdict,
)
from app.agent.repository import (
    load_agent_progress,
    store_agent_summary,
    store_fix,
    store_hypotheses,
    store_verdict,
)
from app.core.config import Settings, heartbeat_interval_s
from app.core.db import transaction
from app.core.errors import RETRY_AFTER_DETAIL, AppError, ErrorCode
from app.core.http import jittered_backoff
from app.core.logging import run_id_var
from app.llm.model import LLMRuntime
from app.llm.repository import count_answered_calls, load_run_budget
from app.publish.controller import Saver, completion_status, publish_run
from app.publish.model import PublicationRecord, PublicationStatus, PublishResult
from app.publish.repository import (
    claim_next_publication,
    count_fixed,
    extend_publication_lease,
    finish_publication,
    lock_expired_publications,
    requeue_publication,
    save_publication_progress,
)
from app.repomap.controller import dump_repo_map, map_config_hash, map_repo
from app.repomap.model import REPO_MAP_SCHEMA_VERSION, RepoMap
from app.repomap.repository import get_cached_map, store_map
from app.repos.controller import checkout_commit, remove_workspace
from app.runs.model import SETTLED_STATUSES, EventType, RunRecord, RunStatus
from app.runs.repository import (
    append_event,
    claim_next_run,
    complete_run,
    extend_lease,
    fail_run,
    get_run_statuses,
    hold_run_lease,
    lock_expired_runs,
    requeue_run,
    store_scan,
    transition_status,
)
from app.sandbox.controller import (
    exec_in_session,
    is_too_old,
    list_sandbox_containers,
    open_sandbox_session,
    remove_container,
    trim_for_storage,
)
from app.sandbox.model import ContainerInfo, SandboxInfo, SandboxReport, SandboxSession, SessionExec
from app.sandbox.repository import upsert_baseline
from app.scanners.controller import run_scan, scan_summary_event
from app.scanners.model import ScanReport
from app.worker.model import (
    AttemptFolder,
    JobOutcome,
    LeaseEnd,
    OutcomeKind,
    PipelineResult,
    PipelineStep,
    RunFolder,
)

logger = logging.getLogger(__name__)

GITHUB_CLONE_URL = "https://github.com/{full_name}.git"
FULL_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
TRANSIENT_CODES = frozenset(
    {
        ErrorCode.GITHUB_RATE_LIMITED,
        ErrorCode.UPSTREAM_FAILED,
        ErrorCode.DB_UNAVAILABLE,
        ErrorCode.SERVER_BUSY,
        ErrorCode.SANDBOX_UNAVAILABLE,
        ErrorCode.LLM_UNAVAILABLE,
    }
)
PERMANENT_CLONE_REASONS = frozenset({"git_missing", "sha_mismatch", "exists", "invalid_repo_name"})
POLL_JITTER = (0.8, 1.2)
TOKEN_PREFIX_CHARS = 8
ATTEMPT_PREFIX = "attempt-"
WORKER_LOST_MESSAGE = "The worker running this run stopped responding"
INTERNAL_ERROR_MESSAGE = "Unexpected worker error"

Renewer = Callable[[], Awaitable[bool]]
Cloner = Callable[[RunRecord, Path, Settings], Awaitable[None]]
Mapper = Callable[[Path, Settings], Awaitable[RepoMap]]
Pipeline = Callable[[RunRecord, Path, AsyncEngine, Settings], Awaitable[PipelineResult]]
Sandbox = Callable[[RunRecord, Path, Settings], AbstractAsyncContextManager[SandboxSession]]
Scanner = Callable[[RunRecord, Path, Settings], Awaitable[ScanReport]]
AgentStep = Callable[
    [RunRecord, Path, AsyncEngine, Settings, SandboxSession, RepoMap, ScanReport], Awaitable[AgentSummary]
]
ContainerSweeper = Callable[[AsyncEngine, Settings], Awaitable[int]]
Publisher = Callable[[AsyncEngine, PublicationRecord, Settings, Saver], Awaitable[PublishResult]]
PUBLISHING_ONLY = frozenset({RunStatus.PUBLISHING})


def build_worker_id() -> str:
    """Name this worker process for leases and logs.

    Returns:
        ``host:pid:random``, unique even when a process ID is reused.
    """
    return f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:TOKEN_PREFIX_CHARS]}"


def attempt_dir(settings: Settings, run: RunRecord) -> Path:
    """Folder of one claimed attempt of a run.

    Each claim gets its own folder, so a retry never shares files with a git thread from an earlier attempt that
    may still be running after its job was cancelled. The lease token suffix keeps the folder unique even when a
    graceful shutdown gives the attempt number back.

    Args:
        settings: Application settings (``workspace_root``).
        run: Claimed run.

    Returns:
        ``workspace_root/<run_id>/attempt-<n>-<token prefix>``.

    Raises:
        ValueError: When the run holds no lease (a programming error).
    """
    return settings.workspace_root / str(run.id) / attempt_name(run)


def attempt_name(run: RunRecord) -> str:
    """Folder name of a claimed attempt.

    Args:
        run: Claimed run.

    Returns:
        ``attempt-<n>-<first 8 hex characters of the lease token>``.

    Raises:
        ValueError: When the run holds no lease (a programming error).
    """
    if run.lease_token is None:
        raise ValueError("attempt_dir needs a claimed run")
    return f"attempt-{run.attempts}-{run.lease_token.hex[:TOKEN_PREFIX_CHARS]}"


def clone_url_for(full_name: str) -> str:
    """Build the public HTTPS clone URL from the ``owner/name`` GitHub returned at run creation.

    Args:
        full_name: ``owner/name``.

    Returns:
        ``https://github.com/owner/name.git``.

    Raises:
        AppError: CLONE_FAILED with reason ``invalid_repo_name`` when the stored name is not a GitHub name.
    """
    if FULL_NAME_PATTERN.fullmatch(full_name) is None or ".." in full_name:
        raise AppError(ErrorCode.CLONE_FAILED, "Stored repository name is invalid", {"reason": "invalid_repo_name"})
    return GITHUB_CLONE_URL.format(full_name=full_name)


def is_retryable(error: AppError) -> bool:
    """Tell whether a failed attempt may succeed when tried again later.

    Args:
        error: Error that ended the attempt.

    Returns:
        True for transient failures (rate limits, upstream or database outages, git network trouble).
    """
    if error.code == ErrorCode.CLONE_FAILED:
        return error.details.get("reason") not in PERMANENT_CLONE_REASONS
    return error.code in TRANSIENT_CODES


def read_retry_after(error: AppError) -> float | None:
    """Read the server-requested wait from an error, if any.

    Args:
        error: Error that ended the attempt.

    Returns:
        Seconds, or None when the error carries no usable ``retry_after_s``.
    """
    value = error.details.get(RETRY_AFTER_DETAIL)
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return None
    return float(value)


def retry_delay(attempts: int, retry_after_s: float | None, settings: Settings) -> float:
    """Delay before the next attempt: jittered backoff, but never shorter than what the server asked for.

    Args:
        attempts: Attempts used so far (1 after the first claim).
        retry_after_s: Wait requested by the server, if any.
        settings: Application settings (``worker_retry_*``).

    Returns:
        Seconds until the run may be claimed again.
    """
    backoff = jittered_backoff(max(attempts - 1, 0), settings.worker_retry_base_s, settings.worker_retry_max_delay_s)
    return max(backoff, retry_after_s or 0.0)


def decide_outcome(error: BaseException | None, attempts: int, settings: Settings) -> JobOutcome:
    """Decide what happens to a run after an attempt ended.

    Args:
        error: Exception that ended the pipeline, or None on success.
        attempts: Attempts used so far, including this one.
        settings: Application settings.

    Returns:
        COMPLETE on success; RETRY with a delay for a transient error with attempts and delay budget left;
        FAIL with the error code otherwise. Unexpected exceptions fail as ``internal_error`` with a generic message.
    """
    if error is None:
        return JobOutcome(kind=OutcomeKind.COMPLETE)
    if not isinstance(error, AppError):
        return JobOutcome(
            kind=OutcomeKind.FAIL, error_code=ErrorCode.INTERNAL_ERROR.value, error_message=INTERNAL_ERROR_MESSAGE
        )
    failed = JobOutcome(kind=OutcomeKind.FAIL, error_code=error.code.value, error_message=error.message)
    if not is_retryable(error) or attempts >= settings.worker_max_attempts:
        return failed
    delay = retry_delay(attempts, read_retry_after(error), settings)
    if delay > settings.worker_retry_max_delay_s:
        return failed
    return JobOutcome(kind=OutcomeKind.RETRY, delay_s=delay, error_code=error.code.value, error_message=error.message)


def no_thread_can_be_running(error: BaseException | None) -> bool:
    """Tell whether an attempt's folder is safe to delete in the failure path.

    An exception that propagated out of an awaited ``asyncio.to_thread`` means that thread finished. Only a job
    timeout (or a cancellation) can leave a thread still working in the folder.

    Args:
        error: Exception that ended the pipeline.

    Returns:
        True when the error was raised normally, after the step that raised it finished.
    """
    return error is not None and not (isinstance(error, AppError) and error.code == ErrorCode.RUN_TIMEOUT)


async def keep_lease(renew: Renewer, settings: Settings, last_renewal: float) -> LeaseEnd:
    """Renew the lease every third of its length until the lease is lost or can no longer be trusted.

    Rules: a renewal that matches no row means the lease belongs to someone else (``LOST``). A database error is
    retried every ``worker_heartbeat_retry_s``, but if no renewal succeeds before the local deadline
    (last successful renewal + lease - safety margin, on the monotonic clock) the job must stop itself
    (``SELF_FENCED``), because the sweeper may already have handed the run to another worker.

    Args:
        renew: Renews the lease; returns False when fenced out, raises AppError on database errors.
        settings: Application settings (``worker_lease_s``, ``worker_lease_safety_margin_s``,
            ``worker_heartbeat_retry_s``).
        last_renewal: ``time.monotonic()`` taken just before the lease was granted or last renewed.

    Returns:
        Why the job must stop. Never returns while the lease is healthy; cancel the task to stop it.
    """
    interval = heartbeat_interval_s(settings.worker_lease_s)
    trusted_for = settings.worker_lease_s - settings.worker_lease_safety_margin_s
    deadline = last_renewal + trusted_for
    next_try = last_renewal + interval
    while True:
        now = time.monotonic()
        if now >= deadline:
            logger.warning("lease_self_fenced", extra={"seconds_without_renewal": round(now - last_renewal, 2)})
            return LeaseEnd.SELF_FENCED
        if now < next_try:
            await asyncio.sleep(min(next_try, deadline) - now)
            continue
        started = time.monotonic()
        try:
            async with asyncio.timeout(max(deadline - started, 0.0)):
                renewed = await renew()
        except TimeoutError:
            next_try = started + settings.worker_heartbeat_retry_s
            continue
        except AppError as exc:
            logger.warning("heartbeat_failed", extra={"code": exc.code.value, "reason": exc.details.get("reason")})
            next_try = started + settings.worker_heartbeat_retry_s
            continue
        if not renewed:
            logger.warning("lease_lost")
            return LeaseEnd.LOST
        last_renewal = started
        deadline = started + trusted_for
        next_try = started + interval


def make_renewer(engine: AsyncEngine, run: RunRecord, settings: Settings) -> Renewer:
    """Build the database heartbeat for one claimed run.

    Args:
        engine: Shared engine.
        run: Claimed run.
        settings: Application settings.

    Returns:
        Async function that extends the lease and returns False when the lease is no longer ours.
    """

    async def renew() -> bool:
        async with transaction(engine, settings) as conn:
            return await extend_lease(conn, run.id, run.lease_token, settings.worker_lease_s) is not None

    return renew


async def emit(engine: AsyncEngine, run: RunRecord, settings: Settings, event_type: EventType, data: dict) -> None:
    """Record a progress event, only while this worker still holds the run's lease.

    Args:
        engine: Shared engine.
        run: Claimed run.
        settings: Application settings.
        event_type: Kind of event.
        data: Small JSON payload.

    Raises:
        AppError: LEASE_LOST when the lease moved on; DB_UNAVAILABLE.
    """
    async with transaction(engine, settings) as conn:
        await append_event(conn, run.id, event_type, data, lease_token=run.lease_token)


async def clone_commit(run: RunRecord, workspace: Path, settings: Settings) -> None:
    """Download the run's pinned commit into a new, empty folder.

    Args:
        run: Claimed run.
        workspace: Folder to create; must not exist yet.
        settings: Application settings.

    Raises:
        AppError: CLONE_FAILED when the folder already exists, the stored name is invalid or git fails.
    """
    try:
        await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise AppError(
            ErrorCode.CLONE_FAILED, "Workspace already exists", {"step": "workspace", "reason": "exists"}
        ) from exc
    await checkout_commit(clone_url_for(run.repo_full_name), run.commit_sha, workspace, settings)


async def load_or_build_map(
    run: RunRecord, workspace: Path, engine: AsyncEngine, settings: Settings, mapper: Mapper
) -> tuple[PipelineResult, RepoMap]:
    """Reuse the stored map of this commit and configuration, or build and store it.

    Args:
        run: Claimed run.
        workspace: Checked-out repository.
        engine: Shared engine.
        settings: Application settings.
        mapper: Builds the map (``map_repo``; replaceable in tests).

    Returns:
        The cache key of the stored map with whether it came from the cache, and the map itself.
    """
    config_hash = map_config_hash(settings)
    async with transaction(engine, settings) as conn:
        cached = await get_cached_map(conn, run.commit_sha, REPO_MAP_SCHEMA_VERSION, config_hash)
    if cached is None:
        repo_map = await mapper(workspace, settings)
        async with transaction(engine, settings) as conn:
            await store_map(conn, run.commit_sha, REPO_MAP_SCHEMA_VERSION, config_hash, dump_repo_map(repo_map))
    else:
        repo_map = await asyncio.to_thread(RepoMap.model_validate_json, cached)
    result = PipelineResult(
        map_schema_version=REPO_MAP_SCHEMA_VERSION, map_config_hash=config_hash, map_cached=cached is not None
    )
    return result, repo_map


def make_sandbox(info: SandboxInfo) -> Sandbox:
    """Build the real baseline step for a checked sandbox image: a session that takes the baseline and stays open
    for the agent's test runs.

    The container is named after the run and the full lease token, so the container sweeper can tell the current
    attempt's container from an older one. Tar files go into the attempt folder, next to the checkout.

    Args:
        info: Result of ``check_sandbox_ready`` at worker start.

    Returns:
        Function that opens the sandbox session of a claimed run.
    """

    def sandbox(run: RunRecord, workspace: Path, settings: Settings) -> AbstractAsyncContextManager[SandboxSession]:
        if run.lease_token is None:
            raise ValueError("the sandbox step needs a claimed run")
        return open_sandbox_session(workspace, workspace.parent, run.id, run.lease_token.hex, info, settings)

    return sandbox


def make_scanner(info: SandboxInfo) -> Scanner:
    """Build the real scan step for a checked sandbox image.

    The scan container is named like the baseline container plus ``-scan`` and carries the same run and attempt
    labels, so the container sweeper treats it the same way.

    Args:
        info: Result of ``check_sandbox_ready`` at worker start.

    Returns:
        Async function that scans a claimed run's checkout.
    """

    async def scanner(run: RunRecord, workspace: Path, settings: Settings) -> ScanReport:
        if run.lease_token is None:
            raise ValueError("the scan step needs a claimed run")
        return await run_scan(workspace, workspace.parent, run.id, run.lease_token.hex, info, settings)

    return scanner


def baseline_summary(report: SandboxReport) -> dict:
    """Small event payload describing a baseline.

    Args:
        report: Baseline report.

    Returns:
        Status, Python line and counts; never test output.
    """
    return {
        "status": report.status.value,
        "python": report.python,
        "total": report.total,
        "passed": report.passed,
        "failed": report.failed,
        "errors": report.errors,
        "skipped": report.skipped,
    }


async def checkpoint_baseline(engine: AsyncEngine, run: RunRecord, settings: Settings, report: SandboxReport) -> None:
    """Store the baseline as soon as it is known, fenced by the lease, with its ``baseline_ready`` event.

    Args:
        engine: Shared engine.
        run: Claimed run.
        settings: Application settings (``baseline_max_stored_tests``).
        report: Baseline report.

    Raises:
        AppError: LEASE_LOST when the lease moved on; DB_UNAVAILABLE.
    """
    trimmed = trim_for_storage(report, settings.baseline_max_stored_tests)
    async with transaction(engine, settings) as conn:
        await hold_run_lease(conn, run.id, run.lease_token)
        await upsert_baseline(conn, run.id, run.commit_sha, trimmed)
        await append_event(conn, run.id, EventType.BASELINE_READY, baseline_summary(report))


async def checkpoint_scan(engine: AsyncEngine, run: RunRecord, settings: Settings, scan: ScanReport) -> None:
    """Store the scan findings as soon as they are known, fenced by the lease, with their ``scan_ready`` event.

    They must be stored before the agent adds its own findings after them in ``seq`` order.

    Args:
        engine: Shared engine.
        run: Claimed run.
        settings: Application settings.
        scan: Scan report.

    Raises:
        AppError: LEASE_LOST when the lease moved on; DB_UNAVAILABLE.
    """
    async with transaction(engine, settings) as conn:
        await hold_run_lease(conn, run.id, run.lease_token)
        await store_scan(conn, run.id, scan)
        await append_event(conn, run.id, EventType.SCAN_READY, scan_summary_event(scan))


def agent_store(engine: AsyncEngine, run: RunRecord, settings: Settings) -> AgentStore:
    """Bind the agent's checkpoints to this run and lease: each is one fenced transaction with its event.

    Args:
        engine: Shared engine.
        run: Claimed run.
        settings: Application settings.

    Returns:
        The store the agent graph writes through.
    """

    async def save_hypotheses(records: list[HypothesisRecord], summary: AgentSummary) -> dict[str, int]:
        async with transaction(engine, settings) as conn:
            await hold_run_lease(conn, run.id, run.lease_token)
            seqs = await store_hypotheses(conn, run.id, records, summary)
            await append_event(
                conn, run.id, EventType.HYPOTHESES_READY, {"hypotheses": len(records), "selected": summary.selected}
            )
        return seqs

    async def save_verdict(verdict: Verdict) -> None:
        async with transaction(engine, settings) as conn:
            await hold_run_lease(conn, run.id, run.lease_token)
            await store_verdict(conn, run.id, verdict)
            await append_event(
                conn,
                run.id,
                EventType.FINDING_VERIFIED,
                {
                    "seq": verdict.seq,
                    "status": verdict.status.value,
                    "reason": verdict.reason.value if verdict.reason else None,
                },
            )

    async def save_fix(fix: FixResult) -> None:
        async with transaction(engine, settings) as conn:
            await hold_run_lease(conn, run.id, run.lease_token)
            await store_fix(conn, run.id, fix)
            await append_event(
                conn,
                run.id,
                EventType.FINDING_FIXED,
                {
                    "seq": fix.seq,
                    "status": fix.status.value,
                    "reason": fix.reason.value if fix.reason else None,
                    "attempts": fix.attempts,
                    "flagged": fix.status == FixStatus.FIXED and bool(fix.warnings),
                },
            )

    async def save_summary(summary: AgentSummary) -> None:
        async with transaction(engine, settings) as conn:
            await hold_run_lease(conn, run.id, run.lease_token)
            await store_agent_summary(conn, run.id, summary)
            await append_event(conn, run.id, EventType.AGENT_FINISHED, summary.model_dump(mode="json"))

    async def emit_event(event_type: EventType, data: dict) -> None:
        await emit(engine, run, settings, event_type, data)

    return AgentStore(
        save_hypotheses=save_hypotheses,
        save_verdict=save_verdict,
        save_fix=save_fix,
        save_summary=save_summary,
        emit=emit_event,
    )


def agent_skip_reason(session: SandboxSession, runtime: LLMRuntime, settings: Settings) -> str | None:
    """Tell why the agent phase cannot run for this attempt.

    Args:
        session: Sandbox session.
        runtime: LLM runtime.
        settings: Application settings.

    Returns:
        A reason, or None when the agent can run.
    """
    if not settings.agent_enabled:
        return "agent_disabled"
    if not runtime.providers:
        return "no_llm_provider"
    if not session.live:
        return session.unusable_reason or "sandbox_unusable"
    return None


def make_agent(runtime: LLMRuntime, clock: Callable[[], float] = time.monotonic) -> AgentStep:
    """Build the agent step: hunt, triage, verify and fix, resuming from what earlier attempts stored.

    Args:
        runtime: The process's LLM runtime.
        clock: Monotonic clock for the soft deadline.

    Returns:
        Async function that runs the agent phase of a claimed run.
    """

    async def agent(
        run: RunRecord,
        workspace: Path,
        engine: AsyncEngine,
        settings: Settings,
        session: SandboxSession,
        repo_map: RepoMap,
        scan: ScanReport,
    ) -> AgentSummary:
        store = agent_store(engine, run, settings)
        async with transaction(engine, settings) as conn:
            stored, records = await load_agent_progress(conn, run.id)
            answered = await count_answered_calls(conn, run.id)
        if stored is not None and stored.phase == AgentPhase.DONE:
            return stored
        budget = await load_run_budget(engine, run.id, settings)
        skipped = agent_skip_reason(session, runtime, settings)
        if skipped is not None:
            summary = AgentSummary(phase=AgentPhase.DONE, skipped_reason=skipped, tokens_used=budget.used)
            await store.save_summary(summary)
            return summary
        ctx = AgentContext(
            settings=settings,
            runtime=runtime,
            budget=budget,
            repo_dir=workspace,
            repo_map=repo_map,
            scan_findings=scan.findings,
            baseline=session.report,
            run_repro=partial(run_in_session, session, settings),
            run_suite=partial(run_suite_in_session, session, settings),
            store=store,
            deadline=clock() + settings.agent_verify_timeout_s,
            clock=clock,
        )
        state = resume_state(stored, records)
        state.llm_calls = answered
        state = await run_agent_phase(ctx, state)
        return summarize(ctx, state, AgentPhase.DONE)

    return agent


async def run_in_session(
    session: SandboxSession, settings: Settings, files: dict[str, str], targets: list[str], timeout_s: float
) -> SessionExec | None:
    """Adapter from the agent's repro runner signature to ``exec_in_session``.

    Args:
        session: Live session.
        settings: Application settings.
        files: Files to add to the repository.
        targets: Test files or node IDs.
        timeout_s: Wall-clock limit.

    Returns:
        The session run, or None when the session can no longer be used.
    """
    return await exec_in_session(session, files, targets, timeout_s, settings)


async def run_suite_in_session(
    session: SandboxSession, settings: Settings, files: dict[str, str]
) -> SessionExec | None:
    """Run the repository's whole test suite in the session with some files replaced, under the baseline's limits.

    Args:
        session: Live session.
        settings: Application settings (``sandbox_test_timeout_s``, ``sandbox_per_test_timeout_s``).
        files: Patched files.

    Returns:
        The session run, or None when the session can no longer be used.
    """
    return await exec_in_session(
        session, files, [], settings.sandbox_test_timeout_s, settings, settings.sandbox_per_test_timeout_s
    )


async def run_pipeline(
    run: RunRecord,
    workspace: Path,
    engine: AsyncEngine,
    settings: Settings,
    *,
    sandbox: Sandbox,
    scanner: Scanner,
    agent: AgentStep | None = None,
    clone: Cloner = clone_commit,
    mapper: Mapper = map_repo,
) -> PipelineResult:
    """Pipeline: clone the pinned commit, load or build its repo map, take the test baseline in a sandbox session,
    run the static scan in its own container, then let the agent hunt, verify and fix bugs in the still-open session.

    The baseline and the scan are stored as soon as they are known (fenced checkpoints), so the agent's findings
    come after the scan's in ``seq`` order and a retried attempt can resume the agent. A failing install, failing
    tests or a scanner that breaks describe the repository (or one tool), so they end in a report, not an error.
    Only infrastructure problems raise (``SANDBOX_UNAVAILABLE`` and ``LLM_UNAVAILABLE`` are retried,
    ``SANDBOX_FAILED`` fails the run).

    Args:
        run: Claimed run.
        workspace: Fresh folder for this attempt's checkout.
        engine: Shared engine.
        settings: Application settings.
        sandbox: Opens the sandbox session (``make_sandbox(info)``; a fake in tests). Required, so no pipeline skips
            it by accident.
        scanner: Scan step (``make_scanner(info)``; a fake in tests). Required for the same reason.
        agent: Agent step (``make_agent(runtime)``); the worker always passes it, tests without an LLM leave it out.
        clone: Clone step (replaceable in tests).
        mapper: Map builder (replaceable in tests).

    Returns:
        The repo map cache key, the baseline trimmed for storage, the scan and the agent summary.

    Raises:
        AppError: From any step; LEASE_LOST when the lease moved on between steps.
    """
    await emit(engine, run, settings, EventType.STEP_STARTED, {"step": PipelineStep.CLONE.value})
    await clone(run, workspace, settings)
    await emit(engine, run, settings, EventType.STEP_FINISHED, {"step": PipelineStep.CLONE.value})
    await emit(engine, run, settings, EventType.STEP_STARTED, {"step": PipelineStep.MAP.value})
    result, repo_map = await load_or_build_map(run, workspace, engine, settings, mapper)
    await emit(
        engine, run, settings, EventType.STEP_FINISHED, {"step": PipelineStep.MAP.value, "cached": result.map_cached}
    )
    await emit(engine, run, settings, EventType.STEP_STARTED, {"step": PipelineStep.BASELINE.value})
    async with sandbox(run, workspace, settings) as session:
        report = session.report
        await emit(
            engine,
            run,
            settings,
            EventType.STEP_FINISHED,
            {
                "step": PipelineStep.BASELINE.value,
                **baseline_summary(report),
                "install_s": round(report.install_duration_s, 1),
                "test_s": round(report.test_duration_s, 1),
            },
        )
        await checkpoint_baseline(engine, run, settings, report)
        await emit(engine, run, settings, EventType.STEP_STARTED, {"step": PipelineStep.SCAN.value})
        scan = await scanner(run, workspace, settings)
        await emit(
            engine,
            run,
            settings,
            EventType.STEP_FINISHED,
            {"step": PipelineStep.SCAN.value, **scan_summary_event(scan)},
        )
        await checkpoint_scan(engine, run, settings, scan)
        summary = await agent(run, workspace, engine, settings, session, repo_map, scan) if agent else None
    baseline = trim_for_storage(report, settings.baseline_max_stored_tests)
    return result.model_copy(update={"baseline": baseline, "scan": scan, "agent": summary})


async def run_attempt(
    pipeline: Pipeline, run: RunRecord, workspace: Path, engine: AsyncEngine, settings: Settings
) -> PipelineResult:
    """Run the pipeline under the job timeout.

    Args:
        pipeline: Pipeline to run.
        run: Claimed run.
        workspace: Fresh folder for this attempt's checkout.
        engine: Shared engine.
        settings: Application settings (``run_job_timeout_s``).

    Returns:
        The pipeline result.

    Raises:
        AppError: RUN_TIMEOUT when the job takes longer than ``run_job_timeout_s``; anything the pipeline raises.
    """
    scope = asyncio.timeout(settings.run_job_timeout_s)
    try:
        async with scope:
            return await pipeline(run, workspace, engine, settings)
    except TimeoutError as exc:
        if not scope.expired():
            raise
        raise AppError(
            ErrorCode.RUN_TIMEOUT,
            f"Run took longer than {settings.run_job_timeout_s:g}s",
            {"timeout_s": settings.run_job_timeout_s},
        ) from exc


async def finish_job(
    engine: AsyncEngine, run: RunRecord, settings: Settings, outcome: JobOutcome, result: PipelineResult | None
) -> RunRecord | None:
    """Write the attempt's outcome and its events in one fenced transaction.

    The baseline, the scan and the agent's work were already stored by fenced checkpoints during the run; completion
    adds the map key, ``map_ready`` and the final status: ``awaiting_approval`` when there are accepted fixes it could
    publish (``completion_status``), else ``done``.

    Args:
        engine: Shared engine.
        run: Claimed run.
        settings: Application settings.
        outcome: What to do with the run.
        result: Pipeline result, required for COMPLETE.

    Returns:
        The updated run, or None when the lease was lost (nothing is written then).

    Raises:
        AppError: DB_UNAVAILABLE.
    """
    async with transaction(engine, settings) as conn:
        if outcome.kind == OutcomeKind.COMPLETE and result is not None:
            fixed = await count_fixed(conn, run.id)
            status = completion_status(fixed, run.repo_full_name, settings)
            record = await complete_run(
                conn, run.id, run.lease_token, result.map_schema_version, result.map_config_hash, status
            )
            if record is not None:
                await append_event(
                    conn,
                    run.id,
                    EventType.MAP_READY,
                    {"schema_version": result.map_schema_version, "cached": result.map_cached},
                )
                data = {"status": status.value} | ({"fixes": fixed} if status == RunStatus.AWAITING_APPROVAL else {})
                await append_event(conn, run.id, EventType.STATUS_CHANGED, data)
            return record
        if outcome.kind == OutcomeKind.RETRY:
            record = await requeue_run(conn, run.id, run.lease_token, outcome.delay_s, count_attempt=True)
            if record is not None:
                await append_event(
                    conn,
                    run.id,
                    EventType.RETRY_SCHEDULED,
                    {"attempt": run.attempts, "delay_s": round(outcome.delay_s, 1), "error_code": outcome.error_code},
                )
                await append_event(conn, run.id, EventType.STATUS_CHANGED, {"status": RunStatus.QUEUED.value})
            return record
        record = await fail_run(
            conn, run.id, run.lease_token, outcome.error_code or "", outcome.error_message or INTERNAL_ERROR_MESSAGE
        )
        if record is not None:
            await append_event(
                conn,
                run.id,
                EventType.STATUS_CHANGED,
                {"status": RunStatus.FAILED.value, "error_code": outcome.error_code},
            )
        return record


async def release_job(engine: AsyncEngine, run: RunRecord, settings: Settings) -> RunRecord | None:
    """Give a run back to the queue at shutdown, without using up one of its attempts.

    Args:
        engine: Shared engine.
        run: Claimed run.
        settings: Application settings.

    Returns:
        The queued run, or None when the lease was already lost.

    Raises:
        AppError: DB_UNAVAILABLE.
    """
    async with transaction(engine, settings) as conn:
        record = await requeue_run(conn, run.id, run.lease_token, 0, count_attempt=False)
        if record is not None:
            await append_event(
                conn, run.id, EventType.STATUS_CHANGED, {"status": RunStatus.QUEUED.value, "reason": "worker_shutdown"}
            )
        return record


async def settle_finished_attempt(
    engine: AsyncEngine, run: RunRecord, settings: Settings, work: asyncio.Task, workdir: Path
) -> OutcomeKind | None:
    """Record the outcome of a pipeline that ran to its end (success or exception).

    Args:
        engine: Shared engine.
        run: Claimed run.
        settings: Application settings.
        work: Finished pipeline task.
        workdir: The attempt's folder.

    Returns:
        The outcome written, or None when nothing could be written (lease lost or database down).
    """
    error = work.exception()
    if error is not None and not isinstance(error, AppError):
        logger.error("job_crashed", exc_info=error)
    if isinstance(error, AppError) and error.code == ErrorCode.LEASE_LOST:
        logger.warning("lease_lost")
        return None
    outcome = decide_outcome(error, run.attempts, settings)
    try:
        record = await finish_job(engine, run, settings, outcome, None if error else work.result())
    except AppError as exc:
        logger.warning("finish_failed", extra={"code": exc.code.value, "outcome": outcome.kind.value})
        return None
    if record is None:
        logger.warning("lease_lost_at_finish", extra={"outcome": outcome.kind.value})
        return None
    if outcome.kind == OutcomeKind.FAIL and no_thread_can_be_running(error):
        await remove_workspace(workdir)
    logger.info(
        "job_finished",
        extra={"outcome": outcome.kind.value, "error_code": outcome.error_code, "attempt": run.attempts},
    )
    return outcome.kind


async def execute_job(
    engine: AsyncEngine,
    run: RunRecord,
    settings: Settings,
    pipeline: Pipeline,
    abort: asyncio.Event,
    claimed_at: float,
) -> OutcomeKind | LeaseEnd | None:
    """Run one claimed attempt while keeping its lease alive.

    Three things race: the pipeline, the lease keeper and the shutdown abort. If the pipeline ends first its
    outcome is written (fenced). If the lease ends first the pipeline is cancelled and nothing is written, because
    the run may already belong to another worker. On abort the pipeline is cancelled and the run is released back
    to the queue. A cancelled pipeline can leave a git thread running, so its folder is left for TTL cleanup.

    Args:
        engine: Shared engine.
        run: Claimed run.
        settings: Application settings.
        pipeline: Pipeline to run.
        abort: Set by the worker when the shutdown grace period is over.
        claimed_at: ``time.monotonic()`` taken just before the claim transaction started.

    Returns:
        The outcome written, the reason the lease ended, or None when nothing could be written.
    """
    run_id_var.set(str(run.id))
    workdir = attempt_dir(settings, run)
    logger.info("job_started", extra={"attempt": run.attempts, "repo": run.repo_full_name})
    work = asyncio.create_task(run_attempt(pipeline, run, workdir / "repo", engine, settings))
    lease = asyncio.create_task(keep_lease(make_renewer(engine, run, settings), settings, claimed_at))
    aborted = asyncio.create_task(abort.wait())
    await asyncio.wait({work, lease, aborted}, return_when=asyncio.FIRST_COMPLETED)
    if work.done():
        lease.cancel()
        aborted.cancel()
        await asyncio.gather(lease, aborted, return_exceptions=True)
        return await settle_finished_attempt(engine, run, settings, work, workdir)
    work.cancel()
    await asyncio.gather(work, return_exceptions=True)
    if lease.done():
        aborted.cancel()
        if lease.exception() is not None:
            logger.error("lease_keeper_crashed", exc_info=lease.exception())
            return LeaseEnd.SELF_FENCED
        return lease.result()
    lease.cancel()
    await asyncio.gather(lease, return_exceptions=True)
    try:
        record = await release_job(engine, run, settings)
    except AppError as exc:
        logger.warning("release_failed", extra={"code": exc.code.value})
        return None
    logger.info("job_released", extra={"attempt": run.attempts, "released": record is not None})
    return None


async def claim_one(engine: AsyncEngine, settings: Settings, worker_id: str) -> RunRecord | None:
    """Claim the next due run and record that it started, in one transaction.

    Args:
        engine: Shared engine.
        settings: Application settings.
        worker_id: This worker's name.

    Returns:
        The claimed run, or None when nothing is due.

    Raises:
        AppError: DB_UNAVAILABLE.
    """
    async with transaction(engine, settings) as conn:
        run = await claim_next_run(conn, worker_id, settings.worker_lease_s)
        if run is not None:
            await append_event(
                conn, run.id, EventType.STATUS_CHANGED, {"status": RunStatus.RUNNING.value, "attempt": run.attempts}
            )
        return run


async def sweep_expired(engine: AsyncEngine, settings: Settings) -> int:
    """Recover runs whose worker stopped renewing its lease: requeue them with backoff, or fail them when out of
    attempts.

    Args:
        engine: Shared engine.
        settings: Application settings (``worker_sweep_batch``, ``worker_max_attempts``).

    Returns:
        Number of runs recovered.

    Raises:
        AppError: DB_UNAVAILABLE.
    """
    async with transaction(engine, settings) as conn:
        expired = await lock_expired_runs(conn, settings.worker_sweep_batch)
        for run in expired:
            await append_event(conn, run.id, EventType.LEASE_EXPIRED, {"attempt": run.attempts})
            if run.attempts < settings.worker_max_attempts:
                delay = retry_delay(run.attempts, None, settings)
                await requeue_run(conn, run.id, run.lease_token, delay, count_attempt=True)
                await append_event(
                    conn,
                    run.id,
                    EventType.RETRY_SCHEDULED,
                    {"attempt": run.attempts, "delay_s": round(delay, 1), "error_code": ErrorCode.WORKER_LOST.value},
                )
                await append_event(conn, run.id, EventType.STATUS_CHANGED, {"status": RunStatus.QUEUED.value})
            else:
                await fail_run(conn, run.id, run.lease_token, ErrorCode.WORKER_LOST.value, WORKER_LOST_MESSAGE)
                await append_event(
                    conn,
                    run.id,
                    EventType.STATUS_CHANGED,
                    {"status": RunStatus.FAILED.value, "error_code": ErrorCode.WORKER_LOST.value},
                )
    if expired:
        logger.warning("leases_recovered", extra={"count": len(expired)})
    return len(expired)


def modified_at(path: Path) -> datetime:
    """Last modification time of a folder, as an aware UTC datetime.

    Args:
        path: Folder.

    Returns:
        ``st_mtime`` in UTC.
    """
    return datetime.fromtimestamp(path.stat().st_mtime, UTC)


def scan_workspaces(root: Path) -> list[RunFolder]:
    """List the run folders under the workspace root, with their attempt folders (blocking; call in a thread).

    Only folders named like a run ID are listed: anything else under the root is left alone. Unreadable entries
    are skipped, so one bad folder never stops the cleanup.

    Args:
        root: Workspace root.

    Returns:
        Run folders, each with its attempt folders.
    """
    folders: list[RunFolder] = []
    if not root.is_dir():
        return folders
    for entry in sorted(root.iterdir()):
        try:
            run_id = UUID(entry.name)
        except ValueError:
            continue
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            attempts = [
                AttemptFolder(name=child.name, path=child, modified_at=modified_at(child))
                for child in sorted(entry.iterdir())
                if child.name.startswith(ATTEMPT_PREFIX) and child.is_dir() and not child.is_symlink()
            ]
            folders.append(RunFolder(run_id=run_id, path=entry, modified_at=modified_at(entry), attempts=attempts))
        except OSError as exc:
            logger.warning("workspace_scan_skipped", extra={"folder": entry.name, "exc_type": type(exc).__name__})
    return folders


def plan_cleanup(
    folders: list[RunFolder], runs_by_id: dict[UUID, RunRecord], now: datetime, settings: Settings
) -> list[Path]:
    """Choose which workspace folders to delete.

    Rules (``ttl`` = ``workspace_ttl_s``): a folder whose run no longer exists goes when it is older than ``ttl``;
    a run whose analysis ended (done, failed or any approval or publish state) loses its whole folder ``ttl`` after
    it finished (publishing never reads the checkout); for a queued or running run
    only old attempt folders go, never the attempt a running run is using now. Waiting ``ttl`` also covers any
    thread from a cancelled attempt that may still be finishing.

    Args:
        folders: Result of ``scan_workspaces``.
        runs_by_id: Runs of those folders, from the database.
        now: Current time (UTC).
        settings: Application settings (``workspace_ttl_s``).

    Returns:
        Folders to delete.
    """
    ttl = timedelta(seconds=settings.workspace_ttl_s)
    doomed: list[Path] = []
    for folder in folders:
        run = runs_by_id.get(folder.run_id)
        if run is None:
            if now - folder.modified_at > ttl:
                doomed.append(folder.path)
            continue
        if run.status in SETTLED_STATUSES:
            if now - (run.finished_at or run.updated_at) > ttl:
                doomed.append(folder.path)
            continue
        current = attempt_name(run) if run.status == RunStatus.RUNNING else None
        doomed.extend(
            attempt.path for attempt in folder.attempts if attempt.name != current and now - attempt.modified_at > ttl
        )
    return doomed


async def cleanup_workspaces(engine: AsyncEngine, settings: Settings) -> int:
    """Delete workspace folders that ``plan_cleanup`` picks. Folders live on this host, so each worker cleans its own.

    Args:
        engine: Shared engine.
        settings: Application settings.

    Returns:
        Number of folders fully deleted.

    Raises:
        AppError: DB_UNAVAILABLE.
    """
    folders = await asyncio.to_thread(scan_workspaces, settings.workspace_root)
    if not folders:
        return 0
    async with transaction(engine, settings) as conn:
        runs_by_id = await get_run_statuses(conn, [folder.run_id for folder in folders])
    removed = 0
    for path in plan_cleanup(folders, runs_by_id, datetime.now(UTC), settings):
        removed += await remove_workspace(path)
    if removed:
        logger.info("workspaces_removed", extra={"count": removed})
    return removed


def container_run_id(container: ContainerInfo) -> UUID | None:
    """Read the run ID label of a sandbox container.

    Args:
        container: Labelled container.

    Returns:
        The run ID, or None when the label is missing or not a UUID.
    """
    try:
        return UUID(container.run_id) if container.run_id else None
    except ValueError:
        return None


def plan_container_removals(
    containers: list[ContainerInfo], runs_by_id: dict[UUID, RunRecord], now_epoch: int, settings: Settings
) -> list[str]:
    """Choose which sandbox containers to remove, using what the database knows about their runs.

    Rules: a container whose run is finished, waiting in the queue, or running under another attempt (lease token)
    is an orphan and goes now. The container of the attempt that holds the lease stays. A container whose run is not
    in this database (another environment or the test suite on the same Docker host) only goes when it is older than
    ``sandbox_container_max_age_s``; that age limit also applies to every other container as a safety net.

    Call this with runs loaded *after* the containers were listed: a container only exists once its run was claimed,
    so a run seen afterwards is at least that far along and a current container is never mistaken for an orphan.

    Args:
        containers: Labelled sandbox containers.
        runs_by_id: Their runs from the database.
        now_epoch: Current time in seconds since the epoch.
        settings: Application settings (``sandbox_container_max_age_s``).

    Returns:
        Names of the containers to remove.
    """
    doomed: list[str] = []
    for container in containers:
        run_id = container_run_id(container)
        run = runs_by_id.get(run_id) if run_id is not None else None
        if is_too_old(container, now_epoch, settings):
            doomed.append(container.name)
        elif run is None:
            continue
        elif run.status != RunStatus.RUNNING or run.lease_token is None or container.attempt != run.lease_token.hex:
            doomed.append(container.name)
    return doomed


async def sweep_sandbox_containers(engine: AsyncEngine, settings: Settings) -> int:
    """Remove sandbox containers left behind by crashed or cancelled attempts (``plan_container_removals``).

    Args:
        engine: Shared engine.
        settings: Application settings.

    Returns:
        Number of containers removed.

    Raises:
        AppError: SANDBOX_UNAVAILABLE or SANDBOX_FAILED from docker; DB_UNAVAILABLE.
    """
    containers = await list_sandbox_containers(settings)
    if not containers:
        return 0
    run_ids = [run_id for run_id in map(container_run_id, containers) if run_id is not None]
    async with transaction(engine, settings) as conn:
        runs_by_id = await get_run_statuses(conn, run_ids)
    removed = 0
    for name in plan_container_removals(containers, runs_by_id, int(time.time()), settings):
        removed += await remove_container(name, settings)
    if removed:
        logger.warning("sandbox_containers_swept", extra={"count": removed})
    return removed


def make_publisher(client: httpx.AsyncClient | None) -> Publisher:
    """Build the real publish step around the worker's publish client.

    Args:
        client: GitHub client with the publish token, or None when no token is configured (every job then fails
            with ``publish_no_access``).

    Returns:
        Async function that publishes one claimed publication.
    """

    async def publisher(
        engine: AsyncEngine, publication: PublicationRecord, settings: Settings, save: Saver
    ) -> PublishResult:
        return await publish_run(engine, client, publication, settings, save)

    return publisher


def make_publication_renewer(engine: AsyncEngine, publication: PublicationRecord, settings: Settings) -> Renewer:
    """Build the heartbeat of one claimed publication.

    Args:
        engine: Shared engine.
        publication: Claimed publication.
        settings: Application settings.

    Returns:
        Async function that extends the lease and returns False when it is no longer ours.
    """

    async def renew() -> bool:
        async with transaction(engine, settings) as conn:
            return await extend_publication_lease(
                conn, publication.run_id, publication.lease_token, settings.worker_lease_s
            )

    return renew


def make_publication_saver(engine: AsyncEngine, publication: PublicationRecord, settings: Settings) -> Saver:
    """Build the fenced checkpoint writer of one claimed publication.

    Args:
        engine: Shared engine.
        publication: Claimed publication.
        settings: Application settings.

    Returns:
        Async function that stores progress columns and raises LEASE_LOST when the lease moved on.
    """

    async def save(values: dict) -> None:
        async with transaction(engine, settings) as conn:
            if not await save_publication_progress(conn, publication.run_id, publication.lease_token, values):
                raise AppError(ErrorCode.LEASE_LOST, "Publication lease lost", {"run_id": str(publication.run_id)})

    return save


async def run_publication_attempt(
    publisher: Publisher, engine: AsyncEngine, publication: PublicationRecord, settings: Settings
) -> PublishResult:
    """Run the publish step under ``publish_job_timeout_s``.

    Args:
        publisher: Publish step.
        engine: Shared engine.
        publication: Claimed publication.
        settings: Application settings.

    Returns:
        Where the change landed.

    Raises:
        AppError: RUN_TIMEOUT when the job takes too long; anything the publisher raises.
    """
    scope = asyncio.timeout(settings.publish_job_timeout_s)
    try:
        async with scope:
            return await publisher(engine, publication, settings, make_publication_saver(engine, publication, settings))
    except TimeoutError as exc:
        if not scope.expired():
            raise
        raise AppError(
            ErrorCode.RUN_TIMEOUT,
            f"Publishing took longer than {settings.publish_job_timeout_s:g}s",
            {"timeout_s": settings.publish_job_timeout_s},
        ) from exc


async def fail_publication_run(
    conn: AsyncConnection, publication: PublicationRecord, error_code: str, error_message: str
) -> None:
    """Move a publication's run to ``publish_failed`` with its events, in the caller's transaction.

    Args:
        conn: Connection inside an open transaction.
        publication: The failed publication.
        error_code: Error code.
        error_message: Client-safe message.
    """
    run_id = publication.run_id
    await transition_status(conn, run_id, RunStatus.PUBLISH_FAILED, PUBLISHING_ONLY, error_code, error_message)
    await append_event(conn, run_id, EventType.PUBLISH_FAILED, {"error_code": error_code})
    await append_event(
        conn, run_id, EventType.STATUS_CHANGED, {"status": RunStatus.PUBLISH_FAILED.value, "error_code": error_code}
    )


async def finish_publication_job(
    engine: AsyncEngine,
    publication: PublicationRecord,
    settings: Settings,
    outcome: JobOutcome,
    result: PublishResult | None,
) -> PublicationRecord | None:
    """Write a publish attempt's outcome, the run's status and their events in one fenced transaction.

    Args:
        engine: Shared engine.
        publication: Claimed publication.
        settings: Application settings.
        outcome: What to do with the job.
        result: Publish result, required for COMPLETE.

    Returns:
        The updated publication, or None when the lease was lost (nothing is written then).

    Raises:
        AppError: DB_UNAVAILABLE.
    """
    run_id, token = publication.run_id, publication.lease_token
    async with transaction(engine, settings) as conn:
        if outcome.kind == OutcomeKind.COMPLETE and result is not None:
            progress = result.model_dump(include={"base_branch", "commit_sha", "pr_number", "pr_url"})
            if not await save_publication_progress(conn, run_id, token, progress):
                return None
            record = await finish_publication(conn, run_id, token, PublicationStatus.DONE)
            await transition_status(conn, run_id, RunStatus.PUBLISHED, PUBLISHING_ONLY)
            await append_event(
                conn,
                run_id,
                EventType.PUBLISHED,
                {
                    "pr_number": result.pr_number,
                    "pr_url": result.pr_url,
                    "commit_sha": result.commit_sha,
                    "reused_pr": result.reused_pr,
                },
            )
            await append_event(conn, run_id, EventType.STATUS_CHANGED, {"status": RunStatus.PUBLISHED.value})
            return record
        if outcome.kind == OutcomeKind.RETRY:
            record = await requeue_publication(conn, run_id, token, outcome.delay_s, count_attempt=True)
            if record is not None:
                await append_event(
                    conn,
                    run_id,
                    EventType.RETRY_SCHEDULED,
                    {
                        "job": "publish",
                        "attempt": publication.attempts,
                        "delay_s": round(outcome.delay_s, 1),
                        "error_code": outcome.error_code,
                    },
                )
            return record
        code = outcome.error_code or ErrorCode.INTERNAL_ERROR.value
        message = outcome.error_message or INTERNAL_ERROR_MESSAGE
        record = await finish_publication(conn, run_id, token, PublicationStatus.FAILED, code, message)
        if record is not None:
            await fail_publication_run(conn, publication, code, message)
        return record


async def execute_publication(
    engine: AsyncEngine,
    publication: PublicationRecord,
    settings: Settings,
    publisher: Publisher,
    abort: asyncio.Event,
    claimed_at: float,
) -> OutcomeKind | LeaseEnd | None:
    """Run one claimed publish attempt while keeping its lease alive (the same race as ``execute_job``).

    Args:
        engine: Shared engine.
        publication: Claimed publication.
        settings: Application settings.
        publisher: Publish step.
        abort: Set when the shutdown grace period is over.
        claimed_at: ``time.monotonic()`` taken just before the claim.

    Returns:
        The outcome written, the reason the lease ended, or None when nothing could be written.
    """
    run_id_var.set(str(publication.run_id))
    logger.info("publish_job_started", extra={"attempt": publication.attempts, "repo": publication.repo_full_name})
    work = asyncio.create_task(run_publication_attempt(publisher, engine, publication, settings))
    renewer = make_publication_renewer(engine, publication, settings)
    lease = asyncio.create_task(keep_lease(renewer, settings, claimed_at))
    aborted = asyncio.create_task(abort.wait())
    await asyncio.wait({work, lease, aborted}, return_when=asyncio.FIRST_COMPLETED)
    if work.done():
        lease.cancel()
        aborted.cancel()
        await asyncio.gather(lease, aborted, return_exceptions=True)
        error = work.exception()
        if error is not None and not isinstance(error, AppError):
            logger.error("publish_job_crashed", exc_info=error)
        if isinstance(error, AppError) and error.code == ErrorCode.LEASE_LOST:
            logger.warning("lease_lost")
            return None
        outcome = decide_outcome(error, publication.attempts, settings)
        try:
            record = await finish_publication_job(
                engine, publication, settings, outcome, None if error else work.result()
            )
        except AppError as exc:
            logger.warning("publish_finish_failed", extra={"code": exc.code.value, "outcome": outcome.kind.value})
            return None
        if record is None:
            logger.warning("lease_lost_at_finish", extra={"outcome": outcome.kind.value})
            return None
        logger.info(
            "publish_job_finished",
            extra={"outcome": outcome.kind.value, "error_code": outcome.error_code, "attempt": publication.attempts},
        )
        return outcome.kind
    work.cancel()
    await asyncio.gather(work, return_exceptions=True)
    if lease.done():
        aborted.cancel()
        if lease.exception() is not None:
            logger.error("lease_keeper_crashed", exc_info=lease.exception())
            return LeaseEnd.SELF_FENCED
        return lease.result()
    lease.cancel()
    await asyncio.gather(lease, return_exceptions=True)
    try:
        async with transaction(engine, settings) as conn:
            released = await requeue_publication(conn, publication.run_id, publication.lease_token, 0, False)
    except AppError as exc:
        logger.warning("publish_release_failed", extra={"code": exc.code.value})
        return None
    logger.info("publish_job_released", extra={"released": released is not None})
    return None


async def claim_publication(engine: AsyncEngine, settings: Settings, worker_id: str) -> PublicationRecord | None:
    """Claim the next due publish job and record ``publish_started`` on its run, in one transaction.

    Args:
        engine: Shared engine.
        settings: Application settings.
        worker_id: This worker's name.

    Returns:
        The claimed publication, or None when none is due.

    Raises:
        AppError: DB_UNAVAILABLE.
    """
    async with transaction(engine, settings) as conn:
        publication = await claim_next_publication(conn, worker_id, settings.worker_lease_s)
        if publication is not None:
            await append_event(conn, publication.run_id, EventType.PUBLISH_STARTED, {"attempt": publication.attempts})
        return publication


async def sweep_expired_publications(engine: AsyncEngine, settings: Settings) -> int:
    """Recover publish jobs whose worker stopped renewing: requeue them, or fail them (and their run) when out of
    attempts.

    Args:
        engine: Shared engine.
        settings: Application settings.

    Returns:
        Number of publications recovered.

    Raises:
        AppError: DB_UNAVAILABLE.
    """
    async with transaction(engine, settings) as conn:
        expired = await lock_expired_publications(conn, settings.worker_sweep_batch)
        for publication in expired:
            await append_event(
                conn, publication.run_id, EventType.LEASE_EXPIRED, {"job": "publish", "attempt": publication.attempts}
            )
            if publication.attempts < settings.worker_max_attempts:
                delay = retry_delay(publication.attempts, None, settings)
                await requeue_publication(conn, publication.run_id, publication.lease_token, delay, count_attempt=True)
                await append_event(
                    conn,
                    publication.run_id,
                    EventType.RETRY_SCHEDULED,
                    {
                        "job": "publish",
                        "attempt": publication.attempts,
                        "delay_s": round(delay, 1),
                        "error_code": ErrorCode.WORKER_LOST.value,
                    },
                )
            else:
                await finish_publication(
                    conn,
                    publication.run_id,
                    publication.lease_token,
                    PublicationStatus.FAILED,
                    ErrorCode.WORKER_LOST.value,
                    WORKER_LOST_MESSAGE,
                )
                await fail_publication_run(conn, publication, ErrorCode.WORKER_LOST.value, WORKER_LOST_MESSAGE)
    if expired:
        logger.warning("publish_leases_recovered", extra={"count": len(expired)})
    return len(expired)


async def wait_for_wakeup(stop: asyncio.Event, jobs: set[asyncio.Task], wait_s: float) -> None:
    """Sleep until the timeout, a stop request or a finished job (a free slot), whichever comes first.

    Args:
        stop: Shutdown request.
        jobs: Running job tasks.
        wait_s: Longest wait in seconds.
    """
    stopper = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({stopper, *jobs}, timeout=wait_s, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopper.cancel()
        await asyncio.gather(stopper, return_exceptions=True)


async def run_worker(
    engine: AsyncEngine,
    settings: Settings,
    stop: asyncio.Event,
    pipeline: Pipeline,
    worker_id: str | None = None,
    container_sweeper: ContainerSweeper | None = None,
    publisher: Publisher | None = None,
) -> None:
    """Main worker loop: claim due publish jobs and runs up to ``worker_max_jobs`` (publish jobs first: they are
    short and a human is waiting), sweep expired leases and leftover sandbox containers, shut down gracefully.

    On ``stop``: no more claims; running jobs get ``worker_shutdown_grace_s`` to finish; the rest are cancelled and
    released back to the queue without using up an attempt.

    Args:
        engine: Shared engine.
        settings: Application settings.
        stop: Set to request a graceful shutdown.
        pipeline: Pipeline each job runs (``partial(run_pipeline, sandbox=...)``; fakes in tests).
        worker_id: Name for leases and logs; generated when omitted.
        container_sweeper: Removes orphaned sandbox containers every ``sandbox_sweep_interval_s``
            (``sweep_sandbox_containers``); None turns it off, for tests without Docker.
        publisher: Publish step (``make_publisher(client)``); None never claims publish jobs.
    """
    worker_id = worker_id or build_worker_id()
    jobs: set[asyncio.Task] = set()
    abort = asyncio.Event()
    next_sweep = time.monotonic()
    next_cleanup = time.monotonic()
    next_container_sweep = time.monotonic()
    while not stop.is_set():
        if time.monotonic() >= next_sweep:
            next_sweep = time.monotonic() + settings.worker_sweep_interval_s
            try:
                await sweep_expired(engine, settings)
                await sweep_expired_publications(engine, settings)
            except AppError as exc:
                logger.warning("sweep_failed", extra={"code": exc.code.value})
        if time.monotonic() >= next_cleanup:
            next_cleanup = time.monotonic() + settings.workspace_cleanup_interval_s
            try:
                await cleanup_workspaces(engine, settings)
            except AppError as exc:
                logger.warning("workspace_cleanup_failed", extra={"code": exc.code.value})
        if container_sweeper is not None and time.monotonic() >= next_container_sweep:
            next_container_sweep = time.monotonic() + settings.sandbox_sweep_interval_s
            try:
                await container_sweeper(engine, settings)
            except AppError as exc:
                logger.warning(
                    "container_sweep_failed", extra={"code": exc.code.value, "reason": exc.details.get("reason")}
                )
        claimed = None
        claimed_publication = None
        if len(jobs) < settings.worker_max_jobs:
            claimed_at = time.monotonic()
            try:
                if publisher is not None:
                    claimed_publication = await claim_publication(engine, settings, worker_id)
                if claimed_publication is None:
                    claimed = await claim_one(engine, settings, worker_id)
            except AppError as exc:
                logger.warning("claim_failed", extra={"code": exc.code.value, "reason": exc.details.get("reason")})
                await wait_for_wakeup(stop, set(), settings.worker_db_error_backoff_s)
                continue
        if claimed_publication is not None and publisher is not None:
            job = asyncio.create_task(
                execute_publication(engine, claimed_publication, settings, publisher, abort, claimed_at)
            )
            jobs.add(job)
            job.add_done_callback(jobs.discard)
            continue
        if claimed is not None:
            job = asyncio.create_task(execute_job(engine, claimed, settings, pipeline, abort, claimed_at))
            jobs.add(job)
            job.add_done_callback(jobs.discard)
            continue
        await wait_for_wakeup(stop, jobs, settings.worker_poll_interval_s * random.uniform(*POLL_JITTER))
    logger.info("worker_stopping", extra={"in_flight": len(jobs), "grace_s": settings.worker_shutdown_grace_s})
    if jobs:
        _, pending = await asyncio.wait(set(jobs), timeout=settings.worker_shutdown_grace_s)
        if pending:
            abort.set()
            await asyncio.wait(pending)
