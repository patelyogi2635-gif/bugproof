from pathlib import Path
from uuid import UUID

from app.core.config import Settings
from app.sandbox.controller import LABEL_RUN_ID, docker_control

SANDBOX_FIXTURES = Path(__file__).parent / "fixtures"
SMALL_LIMITS = {
    "sandbox_memory_mb": 512,
    "sandbox_work_mb": 256,
    "sandbox_tmp_mb": 32,
    "sandbox_shm_mb": 16,
    "sandbox_max_repo_mb": 50,
    "sandbox_pids_limit": 128,
    "sandbox_per_test_timeout_s": 3,
    "sandbox_test_timeout_s": 25,
    "session_exec_timeout_s": 20,
    "sandbox_install_timeout_s": 180,
}


def small_settings(workspace: Path, **overrides: object) -> Settings:
    """Build Settings with small sandbox limits so hostile fixtures hit them quickly.

    Args:
        workspace: Workspace root.
        **overrides: Extra or replaced settings.

    Returns:
        Settings for the Docker tests.
    """
    return Settings(_env_file=None, workspace_root=workspace, **{**SMALL_LIMITS, **overrides})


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
