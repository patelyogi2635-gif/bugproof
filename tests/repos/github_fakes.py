from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from app.core.config import Settings
from app.repos.controller import build_github_client
from app.repos.model import RepoInspection, RepoMetadata, TreeStats

OWNER = "octo"
NAME = "demo"
FULL_NAME = f"{OWNER}/{NAME}"
REPO_URL = f"https://github.com/{FULL_NAME}"
SHA = "a" * 40
REPO_PATH = f"/repos/{FULL_NAME}"
COMMIT_PATH = f"{REPO_PATH}/commits/main"
TREE_PATH = f"{REPO_PATH}/git/trees/{SHA}"

Handler = Callable[[httpx.Request], httpx.Response]


def build_settings(tmp_path: Path, **overrides: Any) -> Settings:
    """Build isolated settings with instant backoff so retry tests take milliseconds.

    Args:
        tmp_path: Temporary folder for workspaces.
        **overrides: Settings fields to change.

    Returns:
        Settings that never read the developer's .env.
    """
    values: dict[str, Any] = {"workspace_root": tmp_path / "workspaces", "http_backoff_base_s": 0.0}
    values.update(overrides)
    return Settings(_env_file=None, **values)


def metadata_json(**overrides: Any) -> dict[str, Any]:
    """Build a GitHub repository API response body.

    Args:
        **overrides: Fields to change.

    Returns:
        JSON-like dict.
    """
    data: dict[str, Any] = {
        "full_name": FULL_NAME,
        "default_branch": "main",
        "private": False,
        "archived": False,
        "fork": False,
        "size": 120,
        "language": "Python",
        "clone_url": f"{REPO_URL}.git",
    }
    data.update(overrides)
    return data


def tree_json(paths: list[str] | None = None, size: int = 100, truncated: bool = False) -> dict[str, Any]:
    """Build a GitHub git trees API response body.

    Args:
        paths: Blob paths; a small Python project when omitted.
        size: Size in bytes of each blob.
        truncated: Value of the truncated flag.

    Returns:
        JSON-like dict.
    """
    blob_paths = paths if paths is not None else ["pyproject.toml", "src/demo/app.py", "tests/test_app.py"]
    tree = [{"path": path, "type": "blob", "size": size} for path in blob_paths]
    tree.append({"path": "src", "type": "tree"})
    return {"sha": SHA, "tree": tree, "truncated": truncated}


def happy_routes() -> dict[str, list[httpx.Response]]:
    """Responses for a successful inspection of the default branch.

    Returns:
        Mapping of decoded URL path to the responses it returns in order.
    """
    return {
        REPO_PATH: [httpx.Response(200, json=metadata_json())],
        COMMIT_PATH: [httpx.Response(200, text=SHA)],
        TREE_PATH: [httpx.Response(200, json=tree_json())],
    }


def scripted_handler(routes: dict[str, list[httpx.Response]], calls: list[httpx.Request]) -> Handler:
    """Build a MockTransport handler that replays responses per path and records every request.

    The last response for a path repeats once the list is used up; unknown paths get a 404.

    Args:
        routes: Mapping of decoded URL path to responses, returned in order.
        calls: List that receives each request.

    Returns:
        Handler for httpx.MockTransport.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        queue = routes.get(request.url.path)
        if not queue:
            return httpx.Response(404, json={"message": "Not Found"})
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return handler


def fake_github_client(settings: Settings, handler: Handler) -> httpx.AsyncClient:
    """Build the real GitHub client on top of a fake transport.

    Args:
        settings: Application settings.
        handler: MockTransport handler.

    Returns:
        httpx.AsyncClient that never touches the network.
    """
    return build_github_client(settings, transport=httpx.MockTransport(handler))


def make_inspection(clone_url: str = f"{REPO_URL}.git", commit_sha: str = SHA) -> RepoInspection:
    """Build an inspection result without calling GitHub.

    Args:
        clone_url: Clone URL to store.
        commit_sha: Pinned SHA to store.

    Returns:
        RepoInspection.
    """
    return RepoInspection(
        metadata=RepoMetadata(
            full_name=FULL_NAME,
            default_branch="main",
            is_private=False,
            is_archived=False,
            is_fork=False,
            size_kb=1,
            primary_language="Python",
            clone_url=clone_url,
        ),
        ref="main",
        commit_sha=commit_sha,
        stats=TreeStats(
            total_files=3,
            total_bytes=300,
            python_files=2,
            test_files=1,
            has_ci_workflows=False,
            dependency_files=["pyproject.toml"],
            truncated=False,
        ),
    )
