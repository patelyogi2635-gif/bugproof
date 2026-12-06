from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, Request
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ASYNCPG_URL_PREFIX = "postgresql+asyncpg://"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="BUGPROOF_",
        env_ignore_empty=True,
        extra="ignore",
    )

    app_name: str = "BugProof"
    app_version: str = "0.3.0"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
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
    max_concurrent_clones: int = Field(default=4, gt=0)
    clone_queue_timeout_s: float = Field(default=10.0, gt=0)
    server_busy_retry_after_s: int = Field(default=10, ge=1)
    git_stderr_max_chars: int = Field(default=500, gt=0)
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
