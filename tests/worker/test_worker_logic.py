import asyncio
import signal
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.config import Settings, heartbeat_interval_s, pipeline_budget_s
from app.core.errors import AppError, ErrorCode
from app.runs.model import RunRecord, RunStatus
from app.sandbox.model import ContainerInfo
from app.worker.__main__ import install_signal_handlers, shutdown_signals
from app.worker.controller import (
    attempt_dir,
    clone_url_for,
    decide_outcome,
    is_retryable,
    keep_lease,
    no_thread_can_be_running,
    plan_container_removals,
    read_retry_after,
    retry_delay,
    run_attempt,
)
from app.worker.model import LeaseEnd, OutcomeKind, PipelineResult

LEASE_S = 0.9
MARGIN_S = 0.2
TRUSTED_S = LEASE_S - MARGIN_S


def build(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "worker_lease_s": LEASE_S,
        "worker_lease_safety_margin_s": MARGIN_S,
        "worker_heartbeat_retry_s": 0.05,
        "worker_max_attempts": 3,
        "worker_retry_base_s": 5.0,
        "worker_retry_max_delay_s": 300.0,
    }
    return Settings(_env_file=None, workspace_root=tmp_path / "ws", **(values | overrides))


def make_run(attempts: int = 1, leased: bool = True) -> RunRecord:
    now = datetime.now(UTC)
    return RunRecord(
        id=uuid4(),
        repo_full_name="pallets/itsdangerous",
        repo_url="https://github.com/pallets/itsdangerous",
        ref="main",
        commit_sha="a" * 40,
        status=RunStatus.RUNNING if leased else RunStatus.QUEUED,
        event_seq=1,
        attempts=attempts,
        lease_token=uuid4() if leased else None,
        lease_owner="w" if leased else None,
        lease_expires_at=now if leased else None,
        created_at=now,
        updated_at=now,
    )


def test_default_settings_respect_the_timeout_order() -> None:
    settings = Settings(_env_file=None)
    assert settings.clone_timeout_s < settings.run_job_timeout_s
    assert pipeline_budget_s(settings) < settings.run_job_timeout_s
    assert (
        heartbeat_interval_s(settings.worker_lease_s) + settings.worker_lease_safety_margin_s < settings.worker_lease_s
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"clone_timeout_s": 600.0, "run_job_timeout_s": 600.0},
        {"clone_timeout_s": 700.0, "run_job_timeout_s": 600.0},
        {"worker_lease_s": 30.0, "worker_lease_safety_margin_s": 20.0},
        {"run_job_timeout_s": 700.0},
        {"sandbox_install_timeout_s": 500.0},
    ],
)
def test_unsafe_timeout_order_is_rejected(overrides: dict) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **overrides)


@pytest.mark.parametrize(
    ("code", "details", "expected"),
    [
        (ErrorCode.GITHUB_RATE_LIMITED, {}, True),
        (ErrorCode.UPSTREAM_FAILED, {}, True),
        (ErrorCode.DB_UNAVAILABLE, {}, True),
        (ErrorCode.SERVER_BUSY, {}, True),
        (ErrorCode.CLONE_FAILED, {"reason": "timeout"}, True),
        (ErrorCode.CLONE_FAILED, {"reason": "exit_code"}, True),
        (ErrorCode.CLONE_FAILED, {"reason": "sha_mismatch"}, False),
        (ErrorCode.CLONE_FAILED, {"reason": "git_missing"}, False),
        (ErrorCode.CLONE_FAILED, {"reason": "invalid_repo_name"}, False),
        (ErrorCode.REPO_LIMIT_EXCEEDED, {}, False),
        (ErrorCode.REPO_MAP_FAILED, {}, False),
        (ErrorCode.RUN_TIMEOUT, {}, False),
        (ErrorCode.REPO_NOT_FOUND, {}, False),
    ],
)
def test_is_retryable(code: ErrorCode, details: dict, expected: bool) -> None:
    assert is_retryable(AppError(code, "x", details)) is expected


def test_success_completes(tmp_path: Path) -> None:
    assert decide_outcome(None, 1, build(tmp_path)).kind == OutcomeKind.COMPLETE


def test_unexpected_exception_fails_with_generic_message(tmp_path: Path) -> None:
    outcome = decide_outcome(RuntimeError("secret detail"), 1, build(tmp_path))
    assert outcome.kind == OutcomeKind.FAIL
    assert outcome.error_code == "internal_error"
    assert "secret" not in (outcome.error_message or "")


def test_transient_error_with_attempts_left_retries(tmp_path: Path) -> None:
    outcome = decide_outcome(AppError(ErrorCode.UPSTREAM_FAILED, "GitHub failed"), 1, build(tmp_path))
    assert outcome.kind == OutcomeKind.RETRY
    assert 2.5 <= outcome.delay_s <= 5.0
    assert outcome.error_code == "upstream_failed"


def test_transient_error_on_last_attempt_fails(tmp_path: Path) -> None:
    outcome = decide_outcome(AppError(ErrorCode.UPSTREAM_FAILED, "GitHub failed"), 3, build(tmp_path))
    assert (outcome.kind, outcome.error_code) == (OutcomeKind.FAIL, "upstream_failed")


def test_permanent_error_fails_at_once(tmp_path: Path) -> None:
    outcome = decide_outcome(AppError(ErrorCode.REPO_LIMIT_EXCEEDED, "Too big"), 1, build(tmp_path))
    assert (outcome.kind, outcome.error_message) == (OutcomeKind.FAIL, "Too big")


def test_retry_after_is_honored(tmp_path: Path) -> None:
    error = AppError(ErrorCode.GITHUB_RATE_LIMITED, "Rate limited", {"retry_after_s": 120})
    outcome = decide_outcome(error, 1, build(tmp_path))
    assert (outcome.kind, outcome.delay_s) == (OutcomeKind.RETRY, 120.0)


def test_retry_after_beyond_the_limit_fails(tmp_path: Path) -> None:
    error = AppError(ErrorCode.GITHUB_RATE_LIMITED, "Rate limited", {"retry_after_s": 3600})
    assert decide_outcome(error, 1, build(tmp_path)).kind == OutcomeKind.FAIL


@pytest.mark.parametrize(("value", "expected"), [(5, 5.0), (2.5, 2.5), (-1, None), ("5", None), (True, None)])
def test_read_retry_after(value: object, expected: float | None) -> None:
    assert read_retry_after(AppError(ErrorCode.SERVER_BUSY, "x", {"retry_after_s": value})) == expected


def test_retry_delay_grows_and_is_capped(tmp_path: Path) -> None:
    settings = build(tmp_path, worker_retry_base_s=1.0, worker_retry_max_delay_s=4.0)
    for attempts, ceiling in [(1, 1.0), (2, 2.0), (3, 4.0), (8, 4.0)]:
        assert ceiling / 2 <= retry_delay(attempts, None, settings) <= ceiling


@pytest.mark.parametrize("name", ["pallets/itsdangerous", "a-b/c.d_e", "A/B"])
def test_clone_url_for_valid_names(name: str) -> None:
    assert clone_url_for(name) == f"https://github.com/{name}.git"


@pytest.mark.parametrize("name", ["", "a", "a/b/c", "-a/b", "a/..", "a/b?x", "a/b c", "../b", "a/b@evil.com:x"])
def test_clone_url_for_rejects_bad_names(name: str) -> None:
    with pytest.raises(AppError) as error:
        clone_url_for(name)
    assert error.value.details["reason"] == "invalid_repo_name"


def test_attempt_dir_is_unique_per_claim(tmp_path: Path) -> None:
    settings = build(tmp_path)
    run = make_run(attempts=2)
    path = attempt_dir(settings, run)
    assert path.parent == settings.workspace_root / str(run.id)
    assert path.name == f"attempt-2-{run.lease_token.hex[:8]}"
    again = run.model_copy(update={"lease_token": uuid4()})
    assert attempt_dir(settings, again) != path


def test_attempt_dir_needs_a_claimed_run(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="claimed"):
        attempt_dir(build(tmp_path), make_run(leased=False))


def test_folder_is_kept_when_a_thread_may_still_run() -> None:
    assert no_thread_can_be_running(AppError(ErrorCode.REPO_MAP_FAILED, "x")) is True
    assert no_thread_can_be_running(RuntimeError("bug")) is True
    assert no_thread_can_be_running(AppError(ErrorCode.RUN_TIMEOUT, "x")) is False
    assert no_thread_can_be_running(None) is False


async def test_zero_rows_means_lease_lost_at_once(tmp_path: Path) -> None:
    calls = 0

    async def renew() -> bool:
        nonlocal calls
        calls += 1
        return False

    started = time.monotonic()
    result = await keep_lease(renew, build(tmp_path), started)
    assert result == LeaseEnd.LOST
    assert calls == 1
    assert time.monotonic() - started < TRUSTED_S


async def test_db_errors_are_retried_then_self_fence_at_the_local_deadline(tmp_path: Path) -> None:
    calls = 0

    async def renew() -> bool:
        nonlocal calls
        calls += 1
        raise AppError(ErrorCode.DB_UNAVAILABLE, "down", {"reason": "connect_failed"})

    started = time.monotonic()
    result = await keep_lease(renew, build(tmp_path), started)
    elapsed = time.monotonic() - started
    assert result == LeaseEnd.SELF_FENCED
    assert calls >= 3
    assert TRUSTED_S - 0.05 <= elapsed < LEASE_S


async def test_hanging_renewal_still_self_fences_in_time(tmp_path: Path) -> None:
    async def renew() -> bool:
        await asyncio.sleep(60)
        return True

    started = time.monotonic()
    assert await keep_lease(renew, build(tmp_path), started) == LeaseEnd.SELF_FENCED
    assert time.monotonic() - started < LEASE_S


async def test_a_successful_renewal_after_errors_moves_the_deadline(tmp_path: Path) -> None:
    calls = 0

    async def renew() -> bool:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise AppError(ErrorCode.DB_UNAVAILABLE, "down", {"reason": "connect_failed"})
        return True

    keeper = asyncio.create_task(keep_lease(renew, build(tmp_path), time.monotonic()))
    await asyncio.sleep(LEASE_S * 1.5)
    assert not keeper.done()
    keeper.cancel()
    await asyncio.gather(keeper, return_exceptions=True)
    assert calls >= 3


async def test_run_attempt_turns_the_job_timeout_into_run_timeout(tmp_path: Path) -> None:
    settings = build(tmp_path).model_copy(update={"clone_timeout_s": 0.05, "run_job_timeout_s": 0.1})

    async def slow(*_: object) -> PipelineResult:
        await asyncio.sleep(5)
        raise AssertionError

    with pytest.raises(AppError) as error:
        await run_attempt(slow, make_run(), tmp_path, None, settings)
    assert error.value.code == ErrorCode.RUN_TIMEOUT


async def test_run_attempt_keeps_a_timeout_raised_by_the_pipeline_itself(tmp_path: Path) -> None:
    async def own_timeout(*_: object) -> PipelineResult:
        raise TimeoutError

    with pytest.raises(TimeoutError):
        await run_attempt(own_timeout, make_run(), tmp_path, None, build(tmp_path))


def test_shutdown_signals_include_ctrl_c() -> None:
    assert signal.SIGINT in shutdown_signals()
    assert signal.SIGTERM in shutdown_signals()


async def test_first_signal_stops_gracefully_second_forces_exit() -> None:
    saved = {sig: signal.getsignal(sig) for sig in shutdown_signals()}
    stop = asyncio.Event()
    try:
        install_signal_handlers(asyncio.get_running_loop(), stop)
        handler = signal.getsignal(signal.SIGINT)
        handler(signal.SIGINT, None)
        await asyncio.sleep(0)
        assert stop.is_set()
        with pytest.raises(KeyboardInterrupt):
            handler(signal.SIGINT, None)
    finally:
        for sig, previous in saved.items():
            signal.signal(sig, previous)


NOW_EPOCH = 1_800_000_000


def container_for(run: RunRecord | None, attempt: str | None, age_s: int = 10) -> ContainerInfo:
    run_id = str(run.id) if run is not None else str(uuid4())
    return ContainerInfo(name=f"bugproof-sbx-{run_id}", run_id=run_id, created_epoch=NOW_EPOCH - age_s, attempt=attempt)


def test_container_of_the_current_attempt_is_kept(tmp_path: Path) -> None:
    run = make_run()
    container = container_for(run, run.lease_token.hex)

    assert plan_container_removals([container], {run.id: run}, NOW_EPOCH, build(tmp_path)) == []


@pytest.mark.parametrize("status", [RunStatus.DONE, RunStatus.FAILED, RunStatus.QUEUED])
def test_container_of_a_run_that_is_not_running_is_removed(tmp_path: Path, status: RunStatus) -> None:
    run = make_run().model_copy(update={"status": status, "lease_token": None, "lease_owner": None})
    container = container_for(run, "ab" * 16)

    assert plan_container_removals([container], {run.id: run}, NOW_EPOCH, build(tmp_path)) == [container.name]


def test_container_of_an_older_attempt_is_removed(tmp_path: Path) -> None:
    run = make_run()
    container = container_for(run, uuid4().hex)

    assert plan_container_removals([container], {run.id: run}, NOW_EPOCH, build(tmp_path)) == [container.name]


def test_container_of_an_unknown_run_goes_only_when_old(tmp_path: Path) -> None:
    settings = build(tmp_path)
    fresh = container_for(None, "ab", age_s=10)
    old = container_for(None, "ab", age_s=settings.sandbox_container_max_age_s + 1)
    unlabelled = ContainerInfo(name="bugproof-sbx-x", run_id="not-a-uuid", created_epoch=NOW_EPOCH)

    assert plan_container_removals([fresh, old, unlabelled], {}, NOW_EPOCH, settings) == [old.name]


def test_age_limit_also_applies_to_the_current_attempt(tmp_path: Path) -> None:
    settings = build(tmp_path)
    run = make_run()
    container = container_for(run, run.lease_token.hex, age_s=settings.sandbox_container_max_age_s + 1)

    assert plan_container_removals([container], {run.id: run}, NOW_EPOCH, settings) == [container.name]


def test_sandbox_unavailable_is_retried_and_sandbox_failed_is_not() -> None:
    assert is_retryable(AppError(ErrorCode.SANDBOX_UNAVAILABLE, "down"))
    assert not is_retryable(AppError(ErrorCode.SANDBOX_FAILED, "broken"))
