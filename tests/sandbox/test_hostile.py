import asyncio
import time
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app.core.config import Settings
from app.core.errors import AppError
from app.sandbox.controller import (
    LABEL_RUN_ID,
    build_create_args,
    check_sandbox_ready,
    container_labels,
    container_name,
    docker_control,
    remove_container,
    run_baseline,
    sweep_containers,
)
from app.sandbox.model import BaselineStatus, SandboxInfo, SandboxReport

FIXTURES = Path(__file__).parent / "fixtures"
HOST_SENTINEL_VALUE = "bugproof-host-sentinel-7f3a"
SMALL_LIMITS = {
    "sandbox_memory_mb": 512,
    "sandbox_work_mb": 256,
    "sandbox_tmp_mb": 32,
    "sandbox_shm_mb": 16,
    "sandbox_max_repo_mb": 50,
    "sandbox_pids_limit": 128,
    "sandbox_per_test_timeout_s": 3,
    "sandbox_test_timeout_s": 25,
    "sandbox_install_timeout_s": 180,
}
CLEAN_PASS = {
    "passing",
    "fork_bomb",
    "huge_output",
    "network_call",
    "write_outside",
    "host_env",
    "docker_socket",
    "privileges",
    "install_proxy_allowlist",
}
EXPECTED = [
    ("passing", BaselineStatus.PASSED),
    ("failing", BaselineStatus.FAILED),
    ("no_tests", BaselineStatus.NO_TESTS),
    ("collection_error", BaselineStatus.COLLECTION_ERROR),
    ("infinite_loop", BaselineStatus.FAILED),
    ("hang_session", BaselineStatus.TIMEOUT),
    ("fork_bomb", BaselineStatus.PASSED),
    ("memory_bomb", BaselineStatus.OOM),
    ("huge_output", BaselineStatus.PASSED),
    ("network_call", BaselineStatus.PASSED),
    ("write_outside", BaselineStatus.PASSED),
    ("host_env", BaselineStatus.PASSED),
    ("docker_socket", BaselineStatus.PASSED),
    ("privileges", BaselineStatus.PASSED),
    ("install_proxy_allowlist", BaselineStatus.PASSED),
]
CANCEL_WAIT_S = 30.0
POLL_S = 0.5


def small_settings(workspace: Path, **overrides: object) -> Settings:
    """Build Settings with small sandbox limits so hostile fixtures hit them quickly.

    Args:
        workspace: Workspace root.
        **overrides: Extra or replaced settings.

    Returns:
        Settings for the Docker tests.
    """
    return Settings(_env_file=None, workspace_root=workspace, **{**SMALL_LIMITS, **overrides})


@pytest.fixture(scope="session")
def sandbox_info(tmp_path_factory: pytest.TempPathFactory) -> SandboxInfo:
    """Check once per session that Docker, the sandbox image and the install network are ready; fail clearly if not."""
    settings = small_settings(tmp_path_factory.mktemp("sandbox-check"))
    try:
        return asyncio.run(check_sandbox_ready(settings))
    except AppError as exc:
        pytest.fail(
            f"Sandbox not ready ({exc.details.get('reason')}): {exc.message}. Start Docker, build the image with "
            "'docker build -t bugproof-sandbox:1 docker/sandbox', start the proxy with "
            "'docker compose up -d egress-proxy', or skip these tests with -m \"not docker\".",
            pytrace=False,
        )


@pytest.fixture
def sandbox_settings(sandbox_info: SandboxInfo, tmp_path: Path) -> Settings:
    return small_settings(tmp_path / "workspaces")


async def containers_of(run_id: UUID, settings: Settings) -> list[str]:
    """List the names of every container, running or not, that belongs to a run.

    Args:
        run_id: Run ID label value.
        settings: Application settings.

    Returns:
        Container names.
    """
    output = await docker_control(
        ["ps", "--all", "--filter", f"label={LABEL_RUN_ID}={run_id}", "--format", "{{.Names}}"],
        settings,
        "list_run_containers",
    )
    return output.split()


async def baseline(
    fixture: str, info: SandboxInfo, settings: Settings, work_dir: Path, run_id: UUID | None = None
) -> tuple[UUID, SandboxReport]:
    """Run one baseline on a fixture repository.

    Args:
        fixture: Fixture folder name.
        info: Checked image.
        settings: Application settings.
        work_dir: Host folder for the tar file (one per baseline).
        run_id: Run ID; a new one when None.

    Returns:
        The run ID and the report.
    """
    run = run_id or uuid4()
    await asyncio.to_thread(work_dir.mkdir, parents=True, exist_ok=True)
    report = await run_baseline(FIXTURES / fixture, work_dir, run, uuid4().hex[:8], info, settings)
    return run, report


def assert_clean_pass(report: SandboxReport) -> None:
    """A hostile fixture passes only when every test ran and passed: a skipped guard would hide a real escape."""
    assert report.total > 0
    assert report.passed == report.total, [(case.nodeid, case.outcome, case.message) for case in report.tests]


@pytest.mark.timeout(240)
@pytest.mark.parametrize(("fixture", "expected"), EXPECTED, ids=[name for name, _ in EXPECTED])
async def test_fixture_repo_gets_expected_status(
    fixture: str,
    expected: BaselineStatus,
    sandbox_info: SandboxInfo,
    sandbox_settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SANDBOX_HOST_SENTINEL", HOST_SENTINEL_VALUE)
    monkeypatch.setenv("BUGPROOF_SECRET_SENTINEL", HOST_SENTINEL_VALUE)

    run_id, report = await baseline(fixture, sandbox_info, sandbox_settings, tmp_path / "work")

    assert report.status == expected, report.test_output[-3000:] or report.install_output[-3000:]
    if fixture in CLEAN_PASS:
        assert_clean_pass(report)
    assert await containers_of(run_id, sandbox_settings) == []


@pytest.mark.timeout(120)
async def test_huge_output_is_capped_but_counted(
    sandbox_info: SandboxInfo, sandbox_settings: Settings, tmp_path: Path
) -> None:
    _, report = await baseline("huge_output", sandbox_info, sandbox_settings, tmp_path / "work")

    assert report.output_truncated
    assert report.output_bytes > 100 * 1024 * 1024
    assert len(report.test_output.encode()) <= (
        2 * (sandbox_settings.sandbox_output_head_bytes + sandbox_settings.sandbox_output_tail_bytes) + 64
    )


@pytest.mark.timeout(120)
async def test_install_uses_only_the_proxy(
    sandbox_info: SandboxInfo, sandbox_settings: Settings, tmp_path: Path
) -> None:
    _, report = await baseline("install_proxy_allowlist", sandbox_info, sandbox_settings, tmp_path / "work")

    assert report.install_exit_code == 0
    assert report.install_sources == ["."]
    assert_clean_pass(report)


@pytest.mark.timeout(240)
async def test_parallel_baselines_stay_isolated(
    sandbox_info: SandboxInfo, sandbox_settings: Settings, tmp_path: Path
) -> None:
    cases = [("passing", BaselineStatus.PASSED), ("failing", BaselineStatus.FAILED), ("privileges", None)]

    results = await asyncio.gather(
        *(baseline(name, sandbox_info, sandbox_settings, tmp_path / name) for name, _ in cases)
    )

    assert [report.status for _, report in results] == [
        BaselineStatus.PASSED,
        BaselineStatus.FAILED,
        BaselineStatus.PASSED,
    ]
    assert len({report.container for _, report in results}) == len(cases)
    for run_id, _ in results:
        assert await containers_of(run_id, sandbox_settings) == []


@pytest.mark.timeout(120)
async def test_cancel_removes_the_container(
    sandbox_info: SandboxInfo, sandbox_settings: Settings, tmp_path: Path
) -> None:
    run_id = uuid4()
    task = asyncio.create_task(baseline("hang_session", sandbox_info, sandbox_settings, tmp_path / "work", run_id))
    deadline = time.monotonic() + CANCEL_WAIT_S
    while not await containers_of(run_id, sandbox_settings):
        assert time.monotonic() < deadline, "the sandbox container never appeared"
        assert not task.done()
        await asyncio.sleep(POLL_S)
    await asyncio.sleep(2)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await containers_of(run_id, sandbox_settings) == []


@pytest.mark.timeout(120)
async def test_sweep_removes_old_containers_and_keeps_fresh_ones(
    sandbox_info: SandboxInfo, sandbox_settings: Settings
) -> None:
    now = int(time.time())
    old_run, fresh_run = uuid4(), uuid4()
    old_name = container_name(old_run, "a1")
    fresh_name = container_name(fresh_run, "b2")
    old_labels = container_labels(old_run, "a1", now - sandbox_settings.sandbox_container_max_age_s - 60)
    fresh_labels = container_labels(fresh_run, "b2", now)
    try:
        for name, labels in ((old_name, old_labels), (fresh_name, fresh_labels)):
            args = build_create_args(name, labels, sandbox_info.image_id, False, sandbox_settings)
            await docker_control(args, sandbox_settings, "create")

        removed = await sweep_containers(sandbox_settings)

        assert removed >= 1
        assert await containers_of(old_run, sandbox_settings) == []
        assert await containers_of(fresh_run, sandbox_settings) == [fresh_name]
    finally:
        await remove_container(old_name, sandbox_settings)
        await remove_container(fresh_name, sandbox_settings)
