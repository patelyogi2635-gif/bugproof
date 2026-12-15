import json
import re
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import Depends, Request
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

ASYNCPG_URL_PREFIX = "postgresql+asyncpg://"
HEARTBEATS_PER_LEASE = 3
SANDBOX_CONTROL_ALLOWANCE = 4
SCAN_TOOL_COUNT = 2
SCAN_CONTROL_ALLOWANCE = 4
AGENT_CONTROL_ALLOWANCE = 4
IMAGE_REF_PATTERN = r"^[a-z0-9][a-z0-9._/-]{0,127}(:[A-Za-z0-9._-]{1,128})?$"
IMAGE_ID_PATTERN = r"^sha256:[0-9a-f]{64}$"
DOCKER_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
PYTHON_VERSION_PATTERN = re.compile(r"3\.[0-9]{1,2}")
RUFF_RULE_PATTERN = re.compile(r"[A-Z]{1,10}[0-9]{0,4}")
BANDIT_RULE_PATTERN = re.compile(r"B[0-9]{3}")
LLM_BASE_URL_PATTERN = r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~-]+)*$"
LLM_MODEL_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$"
REPO_FULL_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
GITHUB_LOGIN_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
ORIGIN_PATTERN = re.compile(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?")
HTTPS_URL_PATTERN = r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?$"
HTTP_URL_PATTERN = r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?$"
OAUTH_CLIENT_ID_PATTERN = r"^[A-Za-z0-9._-]{1,100}$"
TextList = Annotated[tuple[str, ...], NoDecode]


def url_origin(url: str) -> str:
    """Return the origin of a URL: scheme, host and port, without a path.

    Args:
        url: Absolute URL.

    Returns:
        For example ``http://localhost:5173``.
    """
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def agent_hard_limit_s(settings: "Settings") -> float:
    """Longest the agent phase may run: the verify soft deadline plus one LLM call and one repro run that started
    just before it, then (when fixing is on) the fix soft deadline plus one LLM call and one full suite run, each
    with a few docker control calls.

    Args:
        settings: Application settings.

    Returns:
        Seconds.
    """
    verify = (
        settings.agent_verify_timeout_s
        + settings.llm_call_timeout_s
        + settings.session_exec_timeout_s
        + AGENT_CONTROL_ALLOWANCE * settings.sandbox_control_timeout_s
    )
    if not settings.agent_fix_enabled:
        return verify
    return (
        verify
        + settings.agent_fix_timeout_s
        + settings.llm_call_timeout_s
        + settings.sandbox_test_timeout_s
        + AGENT_CONTROL_ALLOWANCE * settings.sandbox_control_timeout_s
    )


def pipeline_budget_s(settings: "Settings") -> float:
    """Longest time the pipeline's own step limits allow, before the map and database work.

    Args:
        settings: Application settings.

    Returns:
        ``clone + install + test + SANDBOX_CONTROL_ALLOWANCE x control`` for the baseline, plus
        ``SCAN_TOOL_COUNT x scan tool + SCAN_CONTROL_ALLOWANCE x control`` for the scan, plus the agent phase's hard
        limit when the agent is enabled, in seconds.
    """
    return (
        settings.clone_timeout_s
        + settings.sandbox_install_timeout_s
        + settings.sandbox_test_timeout_s
        + SANDBOX_CONTROL_ALLOWANCE * settings.sandbox_control_timeout_s
        + SCAN_TOOL_COUNT * settings.scan_tool_timeout_s
        + SCAN_CONTROL_ALLOWANCE * settings.sandbox_control_timeout_s
        + (agent_hard_limit_s(settings) if settings.agent_enabled else 0.0)
    )


def heartbeat_interval_s(lease_s: float) -> float:
    """Return how often a running job renews its lease.

    Args:
        lease_s: Lease length in seconds.

    Returns:
        A third of the lease, so two renewals can fail before the lease runs out.
    """
    return lease_s / HEARTBEATS_PER_LEASE


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="BUGPROOF_",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_name: str = "BugProof"
    app_version: str = "0.10.0"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["text", "json"] = "text"
    log_value_max_chars: int = Field(default=300, ge=20, le=10_000)
    request_id_max_length: int = Field(default=128, ge=16, le=256)
    github_token: SecretStr | None = None
    github_api_url: str = "https://api.github.com"
    http_timeout_s: float = Field(default=15.0, gt=0)
    http_max_retries: int = Field(default=3, ge=0, le=10)
    http_backoff_base_s: float = Field(default=0.5, ge=0)
    http_backoff_max_s: float = Field(default=8.0, ge=0)
    github_max_connections: int = Field(default=20, gt=0)
    github_max_keepalive: int = Field(default=10, ge=0)
    max_repo_size_mb: int = Field(default=50, gt=0)
    max_files: int = Field(default=3000, gt=0)
    clone_timeout_s: float = Field(default=120.0, gt=0)
    git_kill_timeout_s: float = Field(default=5.0, gt=0)
    server_busy_retry_after_s: int = Field(default=10, ge=1)
    git_stderr_max_chars: int = Field(default=500, gt=0)
    git_output_max_bytes: int = Field(default=1024 * 1024, gt=0)
    workspace_root: Path = Path("workspaces")
    repomap_max_file_bytes: int = Field(default=256 * 1024, gt=0)
    repomap_max_files: int = Field(default=3000, gt=0)
    repomap_skip_dirs: tuple[str, ...] = (
        ".venv",
        "venv",
        "env",
        "__pycache__",
        "node_modules",
        "build",
        "dist",
        "site-packages",
        ".tox",
        ".nox",
        ".eggs",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "migrations",
        "vendor",
        "_vendor",
        "third_party",
    )
    repomap_token_budget: int = Field(default=2048, ge=0)
    repomap_chars_per_token: float = Field(default=3.0, gt=0)
    repomap_max_signature_chars: int = Field(default=200, ge=20)
    repomap_max_hotspots: int = Field(default=20, ge=0)
    repomap_weight_complexity: float = Field(default=0.4, ge=0)
    repomap_weight_fan_in: float = Field(default=0.3, ge=0)
    repomap_weight_untested: float = Field(default=0.2, ge=0)
    repomap_weight_size: float = Field(default=0.1, ge=0)
    database_url: SecretStr | None = None
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=5, ge=0)
    db_pool_timeout_s: float = Field(default=5.0, gt=0)
    db_pool_recycle_s: int = Field(default=1800, ge=60)
    db_connect_timeout_s: float = Field(default=5.0, gt=0)
    db_statement_timeout_ms: int = Field(default=10_000, ge=100)
    db_idle_in_transaction_timeout_ms: int = Field(default=30_000, ge=1000)
    db_unavailable_retry_after_s: int = Field(default=5, ge=1)
    db_migration_lock_timeout_ms: int = Field(default=5000, ge=100)
    db_ready_timeout_s: float = Field(default=2.0, gt=0)
    run_dedupe_window_s: int = Field(default=600, ge=0)
    runs_page_default: int = Field(default=20, ge=1)
    runs_page_max: int = Field(default=100, ge=1)
    run_cursor_max_chars: int = Field(default=200, ge=32)
    worker_max_jobs: int = Field(default=2, ge=1, le=64)
    worker_poll_interval_s: float = Field(default=1.0, gt=0)
    worker_lease_s: float = Field(default=60.0, gt=0)
    worker_lease_safety_margin_s: float = Field(default=5.0, gt=0)
    worker_heartbeat_retry_s: float = Field(default=2.0, gt=0)
    worker_sweep_interval_s: float = Field(default=15.0, gt=0)
    worker_sweep_batch: int = Field(default=50, ge=1)
    worker_max_attempts: int = Field(default=3, ge=1, le=20)
    worker_retry_base_s: float = Field(default=5.0, ge=0)
    worker_retry_max_delay_s: float = Field(default=300.0, ge=0)
    worker_shutdown_grace_s: float = Field(default=30.0, ge=0)
    worker_db_error_backoff_s: float = Field(default=5.0, gt=0)
    run_job_timeout_s: float = Field(default=3300.0, gt=0)
    workspace_ttl_s: int = Field(default=3600, ge=0)
    workspace_cleanup_interval_s: float = Field(default=300.0, gt=0)
    max_queued_runs: int = Field(default=100, ge=1)
    runs_per_user_per_day: int | None = Field(default=3, ge=1)
    runs_global_per_day: int | None = Field(default=50, ge=1)
    sse_poll_interval_s: float = Field(default=1.0, gt=0)
    sse_keepalive_s: float = Field(default=15.0, gt=0)
    sse_max_stream_s: float = Field(default=600.0, gt=0)
    sse_batch_size: int = Field(default=100, ge=1, le=1000)
    sse_max_streams: int = Field(default=100, ge=1)
    sse_retry_ms: int = Field(default=2000, ge=100)
    sse_streams_per_user: int = Field(default=3, ge=1)
    auth_github_client_id: str | None = Field(default=None, pattern=OAUTH_CLIENT_ID_PATTERN)
    auth_github_client_secret: SecretStr | None = None
    auth_github_authorize_url: str = Field(
        default="https://github.com/login/oauth/authorize", pattern=HTTPS_URL_PATTERN
    )
    auth_github_token_url: str = Field(default="https://github.com/login/oauth/access_token", pattern=HTTPS_URL_PATTERN)
    auth_ui_url: str = Field(default="http://localhost:5173", pattern=HTTP_URL_PATTERN)
    auth_callback_url: str = Field(default="http://localhost:5173/api/auth/callback", pattern=HTTP_URL_PATTERN)
    auth_allowed_origins: TextList = ("http://localhost:5173",)
    auth_cookie_secure: bool = True
    auth_session_idle_s: int = Field(default=86_400, ge=60)
    auth_session_absolute_s: int = Field(default=604_800, ge=60)
    auth_session_touch_s: int = Field(default=300, ge=1)
    auth_login_state_ttl_s: int = Field(default=600, ge=30, le=3600)
    auth_allowed_github_logins: TextList = ()
    auth_admin_github_logins: TextList = ()
    cors_allowed_origins: TextList = ()
    map_api_max_budget: int = Field(default=16000, ge=0)
    sandbox_docker_bin: str = Field(default="docker", min_length=1)
    sandbox_image: str = Field(default="bugproof-sandbox:2", pattern=IMAGE_REF_PATTERN)
    sandbox_image_id: str | None = Field(default=None, pattern=IMAGE_ID_PATTERN)
    sandbox_image_version: str = Field(default="2", pattern=r"^[0-9]+$")
    sandbox_runtime: str | None = Field(default=None, pattern=DOCKER_NAME_PATTERN)
    sandbox_install_network: str = Field(default="bugproof-sandbox-install", pattern=DOCKER_NAME_PATTERN)
    sandbox_proxy_url: str = Field(default="http://egress-proxy:3128", pattern=r"^http://[A-Za-z0-9.-]+:[0-9]{1,5}$")
    sandbox_uid: int = Field(default=10001, ge=1000, le=65533)
    sandbox_keeper_uid: int = Field(default=10002, ge=1000, le=65533)
    sandbox_memory_mb: int = Field(default=2048, ge=128)
    sandbox_cpus: float = Field(default=1.0, gt=0, le=64)
    sandbox_pids_limit: int = Field(default=256, ge=16)
    sandbox_nofile: int = Field(default=1024, ge=64)
    sandbox_tmp_mb: int = Field(default=256, ge=8)
    sandbox_work_mb: int = Field(default=1024, ge=32)
    sandbox_shm_mb: int = Field(default=64, ge=1)
    sandbox_max_repo_mb: int = Field(default=100, ge=1)
    sandbox_install_timeout_s: float = Field(default=240.0, gt=0)
    sandbox_test_timeout_s: float = Field(default=240.0, gt=0)
    sandbox_per_test_timeout_s: float = Field(default=60.0, gt=0)
    sandbox_control_timeout_s: float = Field(default=30.0, gt=0)
    sandbox_output_head_bytes: int = Field(default=32 * 1024, ge=0)
    sandbox_output_tail_bytes: int = Field(default=32 * 1024, ge=0)
    sandbox_max_junit_bytes: int = Field(default=5 * 1024 * 1024, ge=1024)
    sandbox_max_testcases: int = Field(default=10_000, ge=1)
    sandbox_max_message_chars: int = Field(default=2000, ge=100)
    sandbox_max_config_bytes: int = Field(default=256 * 1024, ge=1024)
    sandbox_python_versions: tuple[str, ...] = ("3.12", "3.13")
    sandbox_default_python: str = "3.13"
    sandbox_container_max_age_s: int = Field(default=4200, ge=60)
    sandbox_sweep_interval_s: float = Field(default=60.0, gt=0)
    baseline_max_stored_tests: int = Field(default=2000, ge=1)
    session_exec_timeout_s: float = Field(default=60.0, gt=0)
    session_max_rebuilds: int = Field(default=2, ge=0, le=10)
    session_details_chars: int = Field(default=8000, ge=500)
    scan_tool_timeout_s: float = Field(default=60.0, gt=0)
    scan_max_output_bytes: int = Field(default=8 * 1024 * 1024, ge=1024)
    scan_max_findings: int = Field(default=500, ge=1)
    scan_max_message_chars: int = Field(default=500, ge=50)
    scan_ruff_select: tuple[str, ...] = ("F", "B", "E9", "PLE", "PLW", "ASYNC", "RUF006")
    scan_ruff_ignore: tuple[str, ...] = ("F401", "F403", "F405", "B008", "B905", "PLW0603", "PLW2901")
    scan_ruff_target_version: str = Field(default="py312", pattern=r"^py3[0-9]{1,2}$")
    scan_bandit_skip: tuple[str, ...] = ("B101", "B404", "B603")
    scan_bandit_min_confidence: Literal["low", "medium", "high"] = "medium"
    findings_page_default: int = Field(default=50, ge=1)
    findings_page_max: int = Field(default=200, ge=1)
    groq_api_key: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None
    llm_provider_order: tuple[Literal["groq", "openrouter"], ...] = ("groq", "openrouter")
    llm_groq_base_url: str = Field(default="https://api.groq.com/openai/v1", pattern=LLM_BASE_URL_PATTERN)
    llm_groq_model: str = Field(default="openai/gpt-oss-120b", pattern=LLM_MODEL_PATTERN)
    llm_groq_rpm: int = Field(default=30, ge=1)
    llm_groq_tpm: int = Field(default=8000, ge=100)
    llm_groq_json_schema: bool = True
    llm_groq_reasoning_effort: Literal["low", "medium", "high"] | None = "low"
    llm_groq_native_tools: bool = True
    llm_groq_small_model: str | None = Field(default="openai/gpt-oss-20b", pattern=LLM_MODEL_PATTERN)
    llm_groq_small_rpm: int = Field(default=30, ge=1)
    llm_groq_small_tpm: int = Field(default=8000, ge=100)
    llm_openrouter_base_url: str = Field(default="https://openrouter.ai/api/v1", pattern=LLM_BASE_URL_PATTERN)
    llm_openrouter_model: str = Field(default="recursive/flint-v1.1:free", pattern=LLM_MODEL_PATTERN)
    llm_openrouter_rpm: int = Field(default=20, ge=1)
    llm_openrouter_tpm: int = Field(default=20_000, ge=100)
    llm_openrouter_json_schema: bool = False
    llm_openrouter_reasoning_effort: Literal["low", "medium", "high"] | None = "low"
    llm_openrouter_native_tools: bool = False
    llm_openrouter_tiers: tuple[Literal["main", "small"], ...] = ("small",)
    llm_connect_timeout_s: float = Field(default=5.0, gt=0)
    llm_read_timeout_s: float = Field(default=60.0, gt=0)
    llm_call_timeout_s: float = Field(default=90.0, gt=0)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    llm_max_timeout_retries: int = Field(default=1, ge=0, le=5)
    llm_backoff_base_s: float = Field(default=1.0, ge=0)
    llm_backoff_max_s: float = Field(default=8.0, ge=0)
    llm_max_wait_s: float = Field(default=20.0, ge=0)
    llm_rate_limit_pause_s: float = Field(default=30.0, gt=0)
    llm_breaker_threshold: int = Field(default=3, ge=1)
    llm_breaker_cooldown_s: float = Field(default=60.0, gt=0)
    llm_auth_cooldown_s: float = Field(default=600.0, gt=0)
    llm_run_token_budget: int = Field(default=200_000, ge=1000)
    llm_max_prompt_tokens: int = Field(default=5000, ge=100)
    llm_max_output_tokens: int = Field(default=2000, ge=16)
    llm_chars_per_token: float = Field(default=3.0, gt=0)
    llm_max_response_bytes: int = Field(default=1024 * 1024, ge=1024)
    llm_max_repair_chars: int = Field(default=4000, ge=100)
    llm_max_error_chars: int = Field(default=300, ge=50)
    llm_failed_generation_log_chars: int = Field(default=500, ge=0, le=4000)
    llm_probe_max_models: int = Field(default=8, ge=1, le=50)
    llm_max_connections: int = Field(default=10, ge=1)
    agent_enabled: bool = True
    agent_max_hypotheses: int = Field(default=8, ge=1, le=20)
    agent_max_verify: int = Field(default=5, ge=1, le=20)
    agent_hunt_max_tool_calls: int = Field(default=4, ge=0, le=10)
    agent_verify_max_tool_calls: int = Field(default=2, ge=0, le=10)
    agent_verify_attempts: int = Field(default=2, ge=1, le=5)
    agent_llm_concurrency: int = Field(default=2, ge=1, le=8)
    agent_max_llm_calls: int = Field(default=40, ge=1, le=500)
    agent_min_call_tokens: int = Field(default=3000, ge=100)
    agent_verify_timeout_s: float = Field(default=720.0, gt=0)
    agent_hunt_map_tokens: int = Field(default=1000, ge=100)
    agent_hunt_source_tokens: int = Field(default=1800, ge=0)
    agent_hunt_max_findings: int = Field(default=15, ge=0, le=100)
    agent_hunt_max_failing_tests: int = Field(default=10, ge=0, le=100)
    agent_read_max_lines: int = Field(default=150, ge=10, le=1000)
    agent_tool_result_max_chars: int = Field(default=3000, ge=500)
    agent_search_max_hits: int = Field(default=30, ge=1, le=500)
    agent_context_max_lines: int = Field(default=80, ge=10, le=400)
    agent_repro_max_chars: int = Field(default=6000, ge=500)
    agent_max_test_functions: int = Field(default=3, ge=1, le=10)
    agent_output_max_chars: int = Field(default=6000, ge=500)
    agent_fix_enabled: bool = True
    agent_fix_attempts: int = Field(default=3, ge=1, le=5)
    agent_fix_max_tool_calls: int = Field(default=2, ge=0, le=10)
    agent_fix_timeout_s: float = Field(default=600.0, gt=0)
    agent_fix_max_edits: int = Field(default=5, ge=1, le=20)
    agent_fix_max_files: int = Field(default=2, ge=1, le=10)
    agent_fix_max_edit_chars: int = Field(default=4000, ge=100)
    agent_fix_max_diff_lines: int = Field(default=80, ge=2)
    agent_fix_max_listed_tests: int = Field(default=20, ge=1, le=200)
    report_max_suggestions: int = Field(default=50, ge=0)
    report_output_max_chars: int = Field(default=2000, ge=200)
    report_markdown_max_chars: int = Field(default=60_000, ge=5000, le=65_000)
    publish_enabled: bool = False
    publish_allowed_repos: tuple[str, ...] = ()
    publish_github_token: SecretStr | None = None
    publish_write_interval_s: float = Field(default=1.0, ge=0)
    publish_job_timeout_s: float = Field(default=300.0, gt=0)
    publish_max_files: int = Field(default=20, ge=1, le=100)
    publish_max_file_bytes: int = Field(default=1024 * 1024, ge=1024)
    publish_reject_reason_max_chars: int = Field(default=500, ge=1, le=5000)
    publish_upstream_message_max_chars: int = Field(default=200, ge=20, le=2000)
    eval_repo_timeout_s: float = Field(default=3600.0, gt=0)
    eval_poll_interval_s: float = Field(default=2.0, gt=0)

    @model_validator(mode="after")
    def check_timeout_order(self) -> "Settings":
        """Reject timeout combinations that would break the worker's safety rules.

        A cancelled job cannot stop its git thread, so the clone must time out before the whole job does. The
        clone, install, test and scan limits plus an allowance for the sandbox's short docker calls must also fit
        inside the job timeout, so a slow step ends with its own status instead of a generic ``run_timeout``. The heartbeat
        runs every third of the lease and the job fences itself ``worker_lease_safety_margin_s``
        before the lease ends, so at least one renewal must fit before that local deadline.

        Returns:
            The unchanged settings.

        Raises:
            ValueError: When the step limits do not fit inside ``run_job_timeout_s`` or the safety margin leaves no
                room for a heartbeat inside the lease.
        """
        if self.clone_timeout_s >= self.run_job_timeout_s:
            raise ValueError("clone_timeout_s must be smaller than run_job_timeout_s")
        if pipeline_budget_s(self) >= self.run_job_timeout_s:
            raise ValueError(
                "clone_timeout_s + sandbox_install_timeout_s + sandbox_test_timeout_s "
                f"+ {SCAN_TOOL_COUNT} x scan_tool_timeout_s "
                f"+ {SANDBOX_CONTROL_ALLOWANCE + SCAN_CONTROL_ALLOWANCE} x sandbox_control_timeout_s "
                "+ the agent phase limit (agent_verify_timeout_s + llm_call_timeout_s + session_exec_timeout_s "
                f"+ {AGENT_CONTROL_ALLOWANCE} x sandbox_control_timeout_s, when agent_enabled; plus "
                "agent_fix_timeout_s + llm_call_timeout_s + sandbox_test_timeout_s "
                f"+ {AGENT_CONTROL_ALLOWANCE} x sandbox_control_timeout_s, when agent_fix_enabled) "
                "must be smaller than run_job_timeout_s"
            )
        if heartbeat_interval_s(self.worker_lease_s) + self.worker_lease_safety_margin_s >= self.worker_lease_s:
            raise ValueError("worker_lease_s / 3 + worker_lease_safety_margin_s must be smaller than worker_lease_s")
        return self

    @model_validator(mode="after")
    def check_sandbox_limits(self) -> "Settings":
        """Reject sandbox settings that could not work together.

        tmpfs pages count toward the container's memory limit, so the writable mounts must fit inside it with room
        left for the tests. A test must time out before the whole test run does. The default Python must be one the
        image provides, and the keeper process must run as a different user than the code it guards against.

        Returns:
            The unchanged settings.

        Raises:
            ValueError: When one of these rules is broken.
        """
        if self.sandbox_work_mb + self.sandbox_tmp_mb + self.sandbox_shm_mb >= self.sandbox_memory_mb:
            raise ValueError("sandbox_work_mb + sandbox_tmp_mb + sandbox_shm_mb must be smaller than sandbox_memory_mb")
        if self.sandbox_max_repo_mb >= self.sandbox_work_mb:
            raise ValueError("sandbox_max_repo_mb must be smaller than sandbox_work_mb")
        if self.run_job_timeout_s >= self.sandbox_container_max_age_s:
            raise ValueError("run_job_timeout_s must be smaller than sandbox_container_max_age_s")
        if self.sandbox_per_test_timeout_s >= self.sandbox_test_timeout_s:
            raise ValueError("sandbox_per_test_timeout_s must be smaller than sandbox_test_timeout_s")
        if self.sandbox_uid == self.sandbox_keeper_uid:
            raise ValueError("sandbox_uid and sandbox_keeper_uid must differ")
        if not self.sandbox_python_versions or any(
            PYTHON_VERSION_PATTERN.fullmatch(version) is None for version in self.sandbox_python_versions
        ):
            raise ValueError("sandbox_python_versions must list versions like 3.13")
        if self.sandbox_default_python not in self.sandbox_python_versions:
            raise ValueError("sandbox_default_python must be one of sandbox_python_versions")
        return self

    @model_validator(mode="after")
    def check_scan_rules(self) -> "Settings":
        """Reject scanner rule codes that are not plain codes, because they become scanner arguments.

        Returns:
            The unchanged settings.

        Raises:
            ValueError: When ``scan_ruff_select`` is empty or a ruff or bandit code has an unexpected shape.
        """
        if not self.scan_ruff_select:
            raise ValueError("scan_ruff_select must list at least one rule")
        if any(RUFF_RULE_PATTERN.fullmatch(code) is None for code in (*self.scan_ruff_select, *self.scan_ruff_ignore)):
            raise ValueError("scan_ruff_select and scan_ruff_ignore must list ruff codes such as B006 or PLE")
        if any(BANDIT_RULE_PATTERN.fullmatch(code) is None for code in self.scan_bandit_skip):
            raise ValueError("scan_bandit_skip must list bandit codes such as B101")
        return self

    @model_validator(mode="after")
    def check_llm_limits(self) -> "Settings":
        """Reject LLM settings that could never work.

        A request is refused when its prompt plus output reservation does not fit in a model's tokens-per-minute
        bucket, so the largest allowed request must fit in every model of the chain, including Groq's small model.
        The small model must differ from the main one, because Groq's limits are per model. The whole-call timeout
        must leave room for the read timeout, so a slow read ends with its own error first.

        Returns:
            The unchanged settings.

        Raises:
            ValueError: When the provider order or OpenRouter's tiers are empty or repeat an entry, the largest
                request does not fit a
                model's TPM limit, the small Groq model equals the main one, or ``llm_read_timeout_s`` is not smaller
                than ``llm_call_timeout_s``.
        """
        if not self.llm_provider_order or len(set(self.llm_provider_order)) != len(self.llm_provider_order):
            raise ValueError("llm_provider_order must list each provider once")
        if not self.llm_openrouter_tiers or len(set(self.llm_openrouter_tiers)) != len(self.llm_openrouter_tiers):
            raise ValueError("llm_openrouter_tiers must list at least one tier, each once")
        largest_request = self.llm_max_prompt_tokens + self.llm_max_output_tokens
        tpm_by_provider = {"groq": self.llm_groq_tpm, "openrouter": self.llm_openrouter_tpm}
        for provider in self.llm_provider_order:
            if largest_request > tpm_by_provider[provider]:
                raise ValueError(f"llm_max_prompt_tokens + llm_max_output_tokens must fit llm_{provider}_tpm")
        if "groq" in self.llm_provider_order and self.llm_groq_small_model is not None:
            if self.llm_groq_small_model == self.llm_groq_model:
                raise ValueError("llm_groq_small_model must differ from llm_groq_model")
            if largest_request > self.llm_groq_small_tpm:
                raise ValueError("llm_max_prompt_tokens + llm_max_output_tokens must fit llm_groq_small_tpm")
        if self.llm_read_timeout_s >= self.llm_call_timeout_s:
            raise ValueError("llm_read_timeout_s must be smaller than llm_call_timeout_s")
        return self

    @model_validator(mode="after")
    def check_agent_limits(self) -> "Settings":
        """Reject agent settings that could not work together (only checked while the agent is enabled).

        The agent verifies a subset of what it hunts, its map must leave room in the prompt for the instructions and
        a tool result, and a session test run must end before the sandbox's whole test limit.

        Returns:
            The unchanged settings.

        Raises:
            ValueError: When one of these rules is broken.
        """
        if not self.agent_enabled:
            return self
        if self.agent_max_verify > self.agent_max_hypotheses:
            raise ValueError("agent_max_verify must not be larger than agent_max_hypotheses")
        if self.agent_hunt_map_tokens * 2 >= self.llm_max_prompt_tokens:
            raise ValueError("agent_hunt_map_tokens must be smaller than half of llm_max_prompt_tokens")
        if self.agent_hunt_map_tokens + self.agent_hunt_source_tokens >= self.llm_max_prompt_tokens:
            raise ValueError(
                "agent_hunt_map_tokens + agent_hunt_source_tokens must be smaller than llm_max_prompt_tokens"
            )
        if self.session_exec_timeout_s >= self.sandbox_test_timeout_s:
            raise ValueError("session_exec_timeout_s must be smaller than sandbox_test_timeout_s")
        return self

    @model_validator(mode="after")
    def check_publish(self) -> "Settings":
        """Reject a publish allowlist entry that is not ``owner/name``.

        Returns:
            The unchanged settings.

        Raises:
            ValueError: When an allowlist entry is not ``owner/name``.
        """
        if any(REPO_FULL_NAME_PATTERN.fullmatch(name) is None or ".." in name for name in self.publish_allowed_repos):
            raise ValueError("publish_allowed_repos must list repositories as owner/name")
        return self

    @model_validator(mode="after")
    def check_auth(self) -> "Settings":
        """Reject login settings that would break the OAuth flow or the cookie and origin rules.

        The client ID and secret come as a pair. The UI and the OAuth callback must live on an allowed origin,
        because the session cookie is only sent back to that origin and state-changing requests are only accepted
        from it. A session's idle limit cannot be longer than its absolute limit. Values are never put in a message.

        Returns:
            The unchanged settings.

        Raises:
            ValueError: When one of these rules is broken, or a login or origin has an unexpected shape.
        """
        if (self.auth_github_client_id is None) != (self.auth_github_client_secret is None):
            raise ValueError("auth_github_client_id and auth_github_client_secret must be set together")
        for field in ("auth_allowed_github_logins", "auth_admin_github_logins"):
            if any(GITHUB_LOGIN_PATTERN.fullmatch(login) is None for login in getattr(self, field)):
                raise ValueError(f"{field} must list GitHub logins")
        for field in ("auth_allowed_origins", "cors_allowed_origins"):
            if any(ORIGIN_PATTERN.fullmatch(origin) is None for origin in getattr(self, field)):
                raise ValueError(f"{field} must list origins such as https://bugproof.example (no path)")
        for field in ("auth_ui_url", "auth_callback_url"):
            if url_origin(getattr(self, field)) not in self.auth_allowed_origins:
                raise ValueError(f"the origin of {field} must be one of auth_allowed_origins")
        if self.auth_session_idle_s > self.auth_session_absolute_s:
            raise ValueError("auth_session_idle_s must not be larger than auth_session_absolute_s")
        return self

    @field_validator(
        "auth_allowed_origins",
        "auth_allowed_github_logins",
        "auth_admin_github_logins",
        "cors_allowed_origins",
        mode="before",
    )
    @classmethod
    def split_list(cls, value: Any) -> Any:
        """Accept a list as a JSON array or as comma-separated text, for example ``alice,bob``.

        Args:
            value: Raw value from the environment or constructor.

        Returns:
            A tuple of trimmed, non-empty entries when the value is text, otherwise the value unchanged.

        Raises:
            ValueError: When text that starts with ``[`` is not a JSON array of strings.
        """
        if not isinstance(value, str):
            return value
        text = value.strip()
        if text.startswith("["):
            try:
                items = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError("expected a JSON array of strings or comma-separated text") from exc
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise ValueError("expected a JSON array of strings or comma-separated text")
            return tuple(item.strip() for item in items if item.strip())
        return tuple(part.strip() for part in text.split(",") if part.strip())

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_log_level(cls, value: Any) -> Any:
        """Accept log levels in any letter case, for example "info".

        Args:
            value: Raw value from the environment or constructor.

        Returns:
            The value upper-cased when it is a string, otherwise unchanged.
        """
        return value.upper() if isinstance(value, str) else value

    @field_validator("log_format", mode="before")
    @classmethod
    def normalize_log_format(cls, value: Any) -> Any:
        """Accept the log format in any letter case, for example "JSON".

        Args:
            value: Raw value from the environment or constructor.

        Returns:
            The value lower-cased when it is a string, otherwise unchanged.
        """
        return value.lower() if isinstance(value, str) else value

    @field_validator("database_url")
    @classmethod
    def require_asyncpg_url(cls, value: SecretStr | None) -> SecretStr | None:
        """Only accept PostgreSQL URLs for the asyncpg driver.

        Args:
            value: Configured database URL, or None when the database is not configured.

        Returns:
            The unchanged value.

        Raises:
            ValueError: When the URL does not start with ``postgresql+asyncpg://``. The URL itself is
                never put in the message, because it contains the password.
        """
        if value is not None and not value.get_secret_value().startswith(ASYNCPG_URL_PREFIX):
            raise ValueError(f"database_url must start with {ASYNCPG_URL_PREFIX}")
        return value

    @field_validator("workspace_root")
    @classmethod
    def resolve_workspace_root(cls, value: Path) -> Path:
        """Turn the workspace root into an absolute path once, at load time.

        Args:
            value: Configured workspace root.

        Returns:
            Absolute, resolved path.
        """
        return value.expanduser().resolve()


def get_settings(request: Request) -> Settings:
    """Return the settings created when the application was built.

    Args:
        request: Incoming request.

    Returns:
        Application settings.
    """
    return request.app.state.settings


SettingsDep = Annotated[Settings, Depends(get_settings)]
