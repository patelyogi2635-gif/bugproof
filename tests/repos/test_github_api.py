from pathlib import Path

import httpx
import pytest

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.repos.controller import (
    backoff_delay,
    collect_warnings,
    enforce_limits,
    fetch_repo_metadata,
    github_get,
    inspect_repo,
    resolve_commit_sha,
    summarize_tree,
)
from app.repos.model import InspectionWarning, RepoRef
from tests.repos.github_fakes import (
    COMMIT_PATH,
    FULL_NAME,
    NAME,
    OWNER,
    REPO_PATH,
    REPO_URL,
    SHA,
    TREE_PATH,
    build_settings,
    fake_github_client,
    happy_routes,
    make_inspection,
    metadata_json,
    scripted_handler,
    tree_json,
)

REPO = RepoRef(owner=OWNER, name=NAME)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return build_settings(tmp_path)


async def run_inspect(
    settings: Settings, routes: dict[str, list[httpx.Response]], ref: str | None = None
) -> tuple[list[httpx.Request], object]:
    calls: list[httpx.Request] = []
    async with fake_github_client(settings, scripted_handler(routes, calls)) as client:
        try:
            result: object = await inspect_repo(client, REPO_URL, ref, settings)
        except AppError as exc:
            result = exc
    return calls, result


async def test_inspect_pins_sha_and_summarizes_tree(settings: Settings) -> None:
    calls, result = await run_inspect(settings, happy_routes())

    assert not isinstance(result, AppError)
    assert result.commit_sha == SHA
    assert result.ref == "main"
    assert result.metadata.full_name == FULL_NAME
    assert result.stats.python_files == 2
    assert result.stats.test_files == 1
    assert result.warnings == []
    assert [request.url.path for request in calls] == [REPO_PATH, COMMIT_PATH, TREE_PATH]
    assert calls[1].headers["accept"] == "application/vnd.github.sha"
    assert calls[2].url.params["recursive"] == "1"
    assert calls[0].headers["x-github-api-version"] == "2022-11-28"
    assert "authorization" not in calls[0].headers


async def test_token_is_sent_as_bearer_header(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, github_token="ghp_fake")

    calls, _ = await run_inspect(settings, happy_routes())

    assert calls[0].headers["authorization"] == "Bearer ghp_fake"


async def test_explicit_ref_is_resolved(settings: Settings) -> None:
    routes = happy_routes()
    routes[f"{REPO_PATH}/commits/v1.0"] = [httpx.Response(200, text=SHA)]

    calls, result = await run_inspect(settings, routes, ref="v1.0")

    assert not isinstance(result, AppError)
    assert result.ref == "v1.0"
    assert calls[1].url.path == f"{REPO_PATH}/commits/v1.0"


@pytest.mark.parametrize("status", [404, 422])
async def test_missing_repo_or_ref_is_not_found(settings: Settings, status: int) -> None:
    routes = happy_routes()
    routes[COMMIT_PATH] = [httpx.Response(status, json={"message": "No commit found"})]

    calls, result = await run_inspect(settings, routes)

    assert isinstance(result, AppError)
    assert result.code is ErrorCode.REPO_NOT_FOUND
    assert result.details == {"repo": FULL_NAME, "ref": None}
    assert len(calls) == 2


async def test_unknown_repo_is_not_found_without_retries(settings: Settings) -> None:
    calls, result = await run_inspect(settings, {})

    assert isinstance(result, AppError)
    assert result.code is ErrorCode.REPO_NOT_FOUND
    assert len(calls) == 1


async def test_primary_rate_limit_fails_fast_with_reset_time(settings: Settings) -> None:
    limited = httpx.Response(
        403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "4102444800"}, json={"message": "limit"}
    )

    calls, result = await run_inspect(settings, {REPO_PATH: [limited]})

    assert isinstance(result, AppError)
    assert result.code is ErrorCode.GITHUB_RATE_LIMITED
    assert result.details["reset_at"] == 4102444800
    assert result.details["retry_after_s"] > 0
    assert len(calls) == 1


async def test_secondary_rate_limit_waits_retry_after_then_succeeds(settings: Settings) -> None:
    routes = happy_routes()
    routes[REPO_PATH] = [
        httpx.Response(403, headers={"retry-after": "0"}, json={"message": "secondary"}),
        httpx.Response(200, json=metadata_json()),
    ]

    calls, result = await run_inspect(settings, routes)

    assert not isinstance(result, AppError)
    assert [request.url.path for request in calls][:2] == [REPO_PATH, REPO_PATH]


async def test_long_retry_after_fails_instead_of_blocking(settings: Settings) -> None:
    limited = httpx.Response(429, headers={"retry-after": "3600"}, json={"message": "slow down"})

    calls, result = await run_inspect(settings, {REPO_PATH: [limited]})

    assert isinstance(result, AppError)
    assert result.code is ErrorCode.GITHUB_RATE_LIMITED
    assert result.details["retry_after_s"] == 3600
    assert len(calls) == 1


async def test_retries_on_503_then_succeeds(settings: Settings) -> None:
    routes = happy_routes()
    routes[REPO_PATH] = [httpx.Response(503), httpx.Response(503), httpx.Response(200, json=metadata_json())]

    calls, result = await run_inspect(settings, routes)

    assert not isinstance(result, AppError)
    assert [request.url.path for request in calls] == [REPO_PATH, REPO_PATH, REPO_PATH, COMMIT_PATH, TREE_PATH]


async def test_gives_up_after_max_retries(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, http_max_retries=2)

    calls, result = await run_inspect(settings, {REPO_PATH: [httpx.Response(502)]})

    assert isinstance(result, AppError)
    assert result.code is ErrorCode.UPSTREAM_FAILED
    assert result.details == {"upstream_status": 502}
    assert len(calls) == 3


async def test_other_client_errors_are_not_retried(settings: Settings) -> None:
    calls, result = await run_inspect(settings, {REPO_PATH: [httpx.Response(401)]})

    assert isinstance(result, AppError)
    assert result.code is ErrorCode.UPSTREAM_FAILED
    assert len(calls) == 1


async def test_transport_errors_are_retried_then_reported(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, http_max_retries=2)
    attempts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ConnectError("connection refused", request=request)

    async with fake_github_client(settings, handler) as client:
        with pytest.raises(AppError) as caught:
            await github_get(client, REPO_PATH, REPO, settings)

    assert caught.value.code is ErrorCode.UPSTREAM_FAILED
    assert caught.value.details == {"reason": "transport"}
    assert isinstance(caught.value.__cause__, httpx.ConnectError)
    assert len(attempts) == 3


async def test_invalid_sha_is_upstream_failure(settings: Settings) -> None:
    routes = {f"{REPO_PATH}/commits/main": [httpx.Response(200, text="<html>not a sha</html>")]}
    async with fake_github_client(settings, scripted_handler(routes, [])) as client:
        with pytest.raises(AppError) as caught:
            await resolve_commit_sha(client, REPO, "main", settings)

    assert caught.value.code is ErrorCode.UPSTREAM_FAILED


async def test_unexpected_metadata_is_upstream_failure(settings: Settings) -> None:
    routes = {REPO_PATH: [httpx.Response(200, json={"unexpected": True})]}
    async with fake_github_client(settings, scripted_handler(routes, [])) as client:
        with pytest.raises(AppError) as caught:
            await fetch_repo_metadata(client, REPO, settings)

    assert caught.value.code is ErrorCode.UPSTREAM_FAILED


async def test_encoded_ref_cannot_change_path_or_add_query(settings: Settings) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, text=SHA)

    async with fake_github_client(settings, handler) as client:
        await resolve_commit_sha(client, REPO, "main?per_page=1&sha=x#frag", settings)

    sent = calls[0].url
    assert sent.query == b""
    assert sent.fragment == ""
    assert sent.raw_path == f"{REPO_PATH}/commits/main%3Fper_page%3D1%26sha%3Dx%23frag".encode()
    assert sent.path == f"{REPO_PATH}/commits/main?per_page=1&sha=x#frag"


def test_backoff_grows_and_is_capped(tmp_path: Path) -> None:
    settings = build_settings(tmp_path, http_backoff_base_s=1.0, http_backoff_max_s=4.0)

    delays = [backoff_delay(attempt, settings) for attempt in range(6)]

    assert 0.5 <= delays[0] <= 1.0
    assert 1.0 <= delays[1] <= 2.0
    assert all(2.0 <= delay <= 4.0 for delay in delays[3:])


def test_summarize_tree_counts_files() -> None:
    entries = tree_json(
        [
            "pyproject.toml",
            "requirements.txt",
            "deep/nested/setup.py",
            "pkg/core.py",
            "pkg/core_test.py",
            "tests/helpers.py",
            "test_top.py",
            "README.md",
            ".github/workflows/ci.yml",
        ],
        size=10,
    )["tree"]

    stats = summarize_tree(entries, truncated=False)

    assert stats.total_files == 9
    assert stats.total_bytes == 90
    assert stats.python_files == 5
    assert stats.test_files == 3
    assert stats.has_ci_workflows
    assert stats.dependency_files == ["pyproject.toml", "requirements.txt"]


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"is_private": True}, "private"),
        ({"total_files": 3001}, "too many files"),
        ({"truncated": True}, "too many files"),
        ({"total_bytes": 50 * 1024 * 1024 + 1}, "larger than 50 MB"),
        ({"python_files": 0}, "no Python files"),
    ],
)
def test_each_limit_is_enforced(settings: Settings, overrides: dict, problem: str) -> None:
    inspection = make_inspection()
    metadata = inspection.metadata.model_copy(update={k: v for k, v in overrides.items() if k == "is_private"})
    stats = inspection.stats.model_copy(update={k: v for k, v in overrides.items() if k != "is_private"})

    with pytest.raises(AppError) as caught:
        enforce_limits(metadata, stats, settings)

    assert caught.value.code is ErrorCode.REPO_LIMIT_EXCEEDED
    assert len(caught.value.details["problems"]) == 1
    assert problem in caught.value.details["problems"][0]


def test_all_broken_limits_are_reported_together(settings: Settings) -> None:
    inspection = make_inspection()
    metadata = inspection.metadata.model_copy(update={"is_private": True})
    stats = inspection.stats.model_copy(update={"python_files": 0, "total_files": 99999})

    with pytest.raises(AppError) as caught:
        enforce_limits(metadata, stats, settings)

    assert len(caught.value.details["problems"]) == 3


def test_limits_at_exact_boundary_pass(settings: Settings) -> None:
    inspection = make_inspection()
    stats = inspection.stats.model_copy(update={"total_files": 3000, "total_bytes": 50 * 1024 * 1024})

    enforce_limits(inspection.metadata, stats, settings)


async def test_limit_breach_stops_inspection(settings: Settings) -> None:
    routes = happy_routes()
    routes[TREE_PATH] = [httpx.Response(200, json=tree_json(["README.md", "main.go"]))]

    _, result = await run_inspect(settings, routes)

    assert isinstance(result, AppError)
    assert result.code is ErrorCode.REPO_LIMIT_EXCEEDED


async def test_zero_test_repo_is_accepted_with_warnings(settings: Settings) -> None:
    routes = happy_routes()
    routes[REPO_PATH] = [httpx.Response(200, json=metadata_json(archived=True))]
    routes[TREE_PATH] = [httpx.Response(200, json=tree_json(["src/app.py"]))]

    _, result = await run_inspect(settings, routes)

    assert not isinstance(result, AppError)
    assert result.warnings == [
        InspectionWarning.NO_TEST_FILES,
        InspectionWarning.NO_DEPENDENCY_FILES,
        InspectionWarning.ARCHIVED,
    ]


def test_healthy_repo_has_no_warnings() -> None:
    inspection = make_inspection()

    assert collect_warnings(inspection.metadata, inspection.stats) == []
