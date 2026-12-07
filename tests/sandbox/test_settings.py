from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def build(tmp_path: Path, **overrides: Any) -> Settings:
    return Settings(_env_file=None, workspace_root=tmp_path, **overrides)


def test_defaults_are_valid(tmp_path: Path) -> None:
    settings = build(tmp_path)

    assert settings.sandbox_python_versions == ("3.12", "3.13")
    assert settings.sandbox_default_python == "3.13"


@pytest.mark.parametrize(
    "overrides",
    [
        {"sandbox_memory_mb": 512, "sandbox_work_mb": 512},
        {"sandbox_max_repo_mb": 2000},
        {"sandbox_per_test_timeout_s": 300},
        {"sandbox_keeper_uid": 10001},
        {"sandbox_default_python": "3.11"},
        {"sandbox_python_versions": ("3.13", "pypy")},
        {"sandbox_python_versions": ()},
        {"sandbox_image": "Bad Image Name"},
        {"sandbox_image_id": "sha256:short"},
        {"sandbox_runtime": "runsc; rm -rf /"},
        {"sandbox_proxy_url": "http://proxy:3128/path?x"},
        {"sandbox_uid": 0},
    ],
)
def test_invalid_sandbox_settings_are_refused(tmp_path: Path, overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        build(tmp_path, **overrides)
