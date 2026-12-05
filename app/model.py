from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="BUGPROOF_", extra="ignore")

    github_token: SecretStr | None = None
    github_api_url: str = "https://api.github.com"
    http_timeout_s: float = 15.0
    http_max_retries: int = 3
    max_repo_size_mb: int = 50
    max_files: int = 3000
    clone_timeout_s: float = 120.0
    workspace_root: Path = Path("/tmp/bugproof/workspaces")


class RepoFetchRequest(BaseModel):
    repo_url: str = Field(min_length=19, max_length=300, examples=["https://github.com/pallets/itsdangerous"])
    ref: str | None = Field(
        default=None, max_length=200, description="Branch, tag or commit SHA. Defaults to the default branch."
    )


class RepoRef(BaseModel):
    owner: str
    name: str
    ref: str | None = None

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


class RepoMetadata(BaseModel):
    full_name: str
    default_branch: str
    is_private: bool
    is_archived: bool
    is_fork: bool
    size_kb: int
    primary_language: str | None
    clone_url: str


class TreeStats(BaseModel):
    total_files: int
    total_bytes: int
    python_files: int
    test_files: int
    has_ci_workflows: bool
    dependency_files: list[str]
    truncated: bool


class RepoInspection(BaseModel):
    metadata: RepoMetadata
    ref: str
    commit_sha: str
    stats: TreeStats


class RepoSnapshot(BaseModel):
    inspection: RepoInspection
    local_path: str
    fetched_at: datetime
