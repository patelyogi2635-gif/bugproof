import base64
import json
import logging
from typing import Any, cast

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.errors import AppError, ErrorCode
from app.publish.controller import publish_run, publish_to_github, repro_path
from app.publish.model import PublishResult
from tests.publish.github_fake import (
    APPROVAL_TOKEN,
    BASE_SHA,
    BASE_TREE_SHA,
    BRANCH,
    FULL_NAME,
    PUBLISH_TOKEN,
    REPO_PATH,
    REPRO,
    SOURCE,
    SOURCE_PATH,
    USER_ID,
    USER_LOGIN,
    FakeClock,
    FakeGitHub,
    fake_client,
    fake_sleeper,
    json_reply,
    make_fix,
    make_publication,
    make_run,
    publish_settings,
    writes,
)

REPORT = "## Confirmed and fixed\n\nreport body\n"
WRITE_ROUTES = [
    f"POST {REPO_PATH}/git/blobs",
    f"POST {REPO_PATH}/git/blobs",
    f"POST {REPO_PATH}/git/trees",
    f"POST {REPO_PATH}/git/commits",
    f"POST {REPO_PATH}/git/refs",
    f"POST {REPO_PATH}/pulls",
]


class Checkpoints:
    def __init__(self) -> None:
        self.saved: list[dict[str, Any]] = []

    async def save(self, values: dict[str, Any]) -> None:
        self.saved.append(values)


async def publish(
    github: FakeGitHub, clock: FakeClock | None = None, publication: Any = None, **settings_overrides: Any
) -> tuple[PublishResult, Checkpoints, FakeClock]:
    settings = publish_settings(**settings_overrides)
    clock = clock or FakeClock()
    checkpoints = Checkpoints()
    async with fake_client(github, settings) as client:
        result = await publish_to_github(
            client,
            make_run(),
            publication or make_publication(),
            [make_fix()],
            REPORT,
            settings,
            checkpoints.save,
            clock=lambda: clock.now,
            sleep=fake_sleeper(clock),
        )
    return result, checkpoints, clock


async def publish_error(github: FakeGitHub, **settings_overrides: Any) -> AppError:
    with pytest.raises(AppError) as caught:
        await publish(github, **settings_overrides)
    return caught.value


def body_of(github: FakeGitHub, route: str) -> dict[str, Any]:
    [request] = [r for r in github.requests if f"{r.method} {r.url.path}" == route]
    return json.loads(request.content)


async def test_normal_publish_sends_the_expected_requests() -> None:
    github = FakeGitHub()

    result, checkpoints, clock = await publish(github)

    assert writes(github) == WRITE_ROUTES
    reads = [f"{r.method} {r.url.path}" for r in github.requests if r.method == "GET"]
    assert reads[:3] == [f"GET {REPO_PATH}", "GET /user", f"GET {REPO_PATH}/git/trees/{BASE_SHA}"]
    tree = body_of(github, f"POST {REPO_PATH}/git/trees")
    assert tree["base_tree"] == BASE_TREE_SHA
    assert [(entry["path"], entry["mode"]) for entry in tree["tree"]] == [
        (SOURCE_PATH, "100644"),
        (repro_path(3), "100644"),
    ]
    commit = body_of(github, f"POST {REPO_PATH}/git/commits")
    assert commit["parents"] == [BASE_SHA]
    assert commit["author"] == {
        "name": "BugProof",
        "email": f"{USER_ID}+{USER_LOGIN}@users.noreply.github.com",
        "date": "2026-12-12T10:00:00Z",
    }
    assert commit["committer"] == commit["author"]
    assert "@​alice" in commit["message"] and "#​12" in commit["message"]
    pull = body_of(github, f"POST {REPO_PATH}/pulls")
    assert (pull["draft"], pull["head"], pull["base"], pull["maintainer_can_modify"]) == (True, BRANCH, "main", False)
    assert pull["body"].endswith(REPORT)
    assert github.refs == {BRANCH: result.commit_sha}
    assert (result.pr_number, result.base_branch, result.reused_ref, result.reused_pr) == (1, "main", False, False)
    assert checkpoints.saved == [
        {"base_branch": "main", "commit_sha": result.commit_sha},
        {"pr_number": 1, "pr_url": f"https://github.com/{FULL_NAME}/pull/1"},
    ]
    assert clock.sleeps == [1.0] * (len(WRITE_ROUTES) - 1)


async def test_the_fixed_file_and_the_repro_test_are_the_committed_content() -> None:
    github = FakeGitHub()

    await publish(github)

    blobs = [json.loads(r.content) for r in github.requests if r.url.path.endswith("/git/blobs") and r.method == "POST"]
    contents = [base64.b64decode(blob["content"]).decode("utf-8") for blob in blobs]
    assert contents == [SOURCE.replace("len(items) - size + 1", "len(items)"), REPRO]


async def test_crlf_files_keep_crlf() -> None:
    crlf = SOURCE.replace("\n", "\r\n")
    github = FakeGitHub(files={SOURCE_PATH: crlf})
    settings = publish_settings()
    clock = FakeClock()
    async with fake_client(github, settings) as client:
        await publish_to_github(
            client,
            make_run(),
            make_publication(),
            [make_fix(source=crlf)],
            REPORT,
            settings,
            Checkpoints().save,
            clock=lambda: clock.now,
            sleep=fake_sleeper(clock),
        )
    first_blob = next(r for r in github.requests if r.url.path.endswith("/git/blobs") and r.method == "POST")
    content = base64.b64decode(json.loads(first_blob.content)["content"]).decode("utf-8")
    assert content == crlf.replace("len(items) - size + 1", "len(items)")


async def test_no_push_access_fails_before_any_write() -> None:
    github = FakeGitHub(push=False)

    error = await publish_error(github)

    assert error.code == ErrorCode.PUBLISH_NO_ACCESS
    assert writes(github) == []


async def test_archived_repository_is_refused() -> None:
    error = await publish_error(FakeGitHub(archived=True))

    assert error.code == ErrorCode.PUBLISH_NO_ACCESS


@pytest.mark.parametrize("status", [401, 403, 404])
async def test_token_without_access_to_the_repository(status: int) -> None:
    github = FakeGitHub(overrides={f"GET {REPO_PATH}": [json_reply(status, {"message": "Not Found"})]})

    error = await publish_error(github)

    assert error.code == ErrorCode.PUBLISH_NO_ACCESS
    assert error.details["step"] == "read_repo" and writes(github) == []


async def test_default_branch_named_like_our_branch_is_refused() -> None:
    error = await publish_error(FakeGitHub(default_branch=BRANCH))

    assert error.code == ErrorCode.PUBLISH_CONFLICT


async def test_branch_that_exists_at_another_commit_is_a_conflict() -> None:
    github = FakeGitHub(refs={BRANCH: "f" * 40})

    error = await publish_error(github)

    assert error.code == ErrorCode.PUBLISH_CONFLICT
    assert github.refs == {BRANCH: "f" * 40} and github.pulls == []


async def test_publishing_twice_reuses_the_branch_and_the_pull_request() -> None:
    github = FakeGitHub()

    first, _, _ = await publish(github)
    second, _, _ = await publish(github)

    assert second.commit_sha == first.commit_sha
    assert (second.pr_number, second.reused_ref, second.reused_pr) == (first.pr_number, True, True)
    assert len(github.pulls) == 1 and list(github.refs) == [BRANCH]


async def test_retry_after_a_crash_after_the_commit_gives_the_same_commit_and_one_pr() -> None:
    github = FakeGitHub(overrides={f"POST {REPO_PATH}/git/refs": [json_reply(502, {})] * 4})

    error = await publish_error(github)
    assert error.code == ErrorCode.UPSTREAM_FAILED and github.refs == {}
    first_commit = next(sha for sha, item in github.objects.items() if item["kind"] == "commits")

    result, _, _ = await publish(github)

    assert result.commit_sha == first_commit
    assert len(github.pulls) == 1 and github.refs == {BRANCH: first_commit}


async def test_retry_after_a_crash_after_the_ref_reuses_it() -> None:
    github = FakeGitHub(overrides={f"GET {REPO_PATH}/pulls": [json_reply(500, {})] * 4})

    error = await publish_error(github)
    assert error.code == ErrorCode.UPSTREAM_FAILED and list(github.refs) == [BRANCH]

    result, _, _ = await publish(github)

    assert result.reused_ref is True and result.reused_pr is False and len(github.pulls) == 1


async def test_a_pr_created_by_a_lost_response_is_found_again() -> None:
    github = FakeGitHub()
    github.pulls.append({"number": 7, "html_url": "https://github.com/octo/demo/pull/7", "head": BRANCH, "draft": True})

    result, _, _ = await publish(github)

    assert (result.pr_number, result.reused_pr) == (7, True)
    assert f"POST {REPO_PATH}/pulls" not in writes(github)


async def test_primary_rate_limit_fails_at_once() -> None:
    limited = json_reply(403, {"message": "API rate limit exceeded"}, {"x-ratelimit-remaining": "0"})
    github = FakeGitHub(overrides={f"POST {REPO_PATH}/git/blobs": [limited]})

    error = await publish_error(github)

    assert error.code == ErrorCode.GITHUB_RATE_LIMITED
    assert writes(github) == [f"POST {REPO_PATH}/git/blobs"]


async def test_secondary_rate_limit_waits_for_retry_after_then_continues() -> None:
    limited = json_reply(403, {"message": "secondary rate limit"}, {"retry-after": "3"})
    github = FakeGitHub(overrides={f"POST {REPO_PATH}/git/trees": [limited]})

    result, _, clock = await publish(github, http_backoff_max_s=8.0)

    assert result.pr_number == 1
    assert 3.0 in clock.sleeps
    assert writes(github).count(f"POST {REPO_PATH}/git/trees") == 2


async def test_long_secondary_rate_limit_becomes_a_retryable_error() -> None:
    limited = json_reply(403, {"message": "secondary rate limit"}, {"retry-after": "120"})
    github = FakeGitHub(overrides={f"POST {REPO_PATH}/git/commits": [limited]})

    error = await publish_error(github)

    assert error.code == ErrorCode.GITHUB_RATE_LIMITED and error.details["retry_after_s"] == 120


async def test_server_errors_are_retried() -> None:
    github = FakeGitHub(overrides={f"POST {REPO_PATH}/git/trees": [json_reply(502, {}), json_reply(503, {})]})

    result, _, _ = await publish(github)

    assert result.pr_number == 1


async def test_transport_errors_are_retried() -> None:
    github = FakeGitHub(overrides={"GET /user": [httpx.ConnectError("boom")]})

    result, _, _ = await publish(github)

    assert result.pr_number == 1


async def test_draft_not_supported_is_a_conflict_and_never_falls_back_to_a_ready_pr() -> None:
    github = FakeGitHub(draft_supported=False)

    error = await publish_error(github)

    assert error.code == ErrorCode.PUBLISH_CONFLICT
    assert error.details["upstream_message"] == "Draft pull requests are not supported in this repository."
    assert error.message == "GitHub refused the change: Draft pull requests are not supported in this repository."
    assert github.pulls == []


async def test_truncated_tree_is_refused() -> None:
    error = await publish_error(FakeGitHub(truncated=True))

    assert error.code == ErrorCode.REPO_LIMIT_EXCEEDED


async def test_existing_repro_path_is_refused_before_any_write() -> None:
    github = FakeGitHub(files={SOURCE_PATH: SOURCE, repro_path(3): "x = 1\n"})

    error = await publish_error(github)

    assert error.code == ErrorCode.PUBLISH_CONFLICT and writes(github) == []


async def test_changed_reviewed_lines_at_the_commit_are_refused_before_any_write() -> None:
    changed = SOURCE.replace('raise ValueError("size must be at least 1")', 'raise ValueError("size < 1")')
    github = FakeGitHub(files={SOURCE_PATH: changed})

    error = await publish_error(github)

    assert error.code == ErrorCode.PUBLISH_CONFLICT
    assert error.message == "A fix does not reproduce the reviewed diff" and writes(github) == []


async def test_a_search_text_that_no_longer_occurs_is_refused() -> None:
    github = FakeGitHub(files={SOURCE_PATH: SOURCE.replace("len(items) - size + 1", "len(items) - size")})

    error = await publish_error(github)

    assert error.code == ErrorCode.PUBLISH_CONFLICT
    assert error.message == "A stored fix no longer applies" and writes(github) == []


async def test_symlinked_source_is_refused() -> None:
    github = FakeGitHub(modes={SOURCE_PATH: "120000"})

    error = await publish_error(github)

    assert error.code == ErrorCode.PUBLISH_CONFLICT and writes(github) == []


async def test_the_token_only_travels_in_the_authorization_header(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    leak = json_reply(422, {"message": f"bad credentials {PUBLISH_TOKEN}"})
    github = FakeGitHub(overrides={f"POST {REPO_PATH}/pulls": [leak]})

    error = await publish_error(github)

    assert PUBLISH_TOKEN not in error.details["upstream_message"]
    assert PUBLISH_TOKEN not in error.message
    assert "[redacted]" in error.details["upstream_message"]
    for request in github.requests:
        assert request.headers["authorization"] == f"Bearer {PUBLISH_TOKEN}"
        assert PUBLISH_TOKEN not in str(request.url)
        assert PUBLISH_TOKEN.encode() not in request.content
        assert APPROVAL_TOKEN.encode() not in request.content
    for record in caplog.records:
        assert PUBLISH_TOKEN not in record.getMessage()
        assert PUBLISH_TOKEN not in json.dumps(record.__dict__, default=str)


NO_ENGINE = cast(AsyncEngine, object())


async def test_publish_run_refuses_when_disabled() -> None:
    settings = publish_settings(publish_enabled=False)

    with pytest.raises(AppError) as caught:
        await publish_run(NO_ENGINE, None, make_publication(), settings, Checkpoints().save)

    assert caught.value.code == ErrorCode.PUBLISH_DISABLED


async def test_publish_run_refuses_a_repository_that_left_the_allowlist() -> None:
    settings = publish_settings(publish_allowed_repos=("octo/other",))

    with pytest.raises(AppError) as caught:
        await publish_run(NO_ENGINE, None, make_publication(), settings, Checkpoints().save)

    assert caught.value.code == ErrorCode.REPO_NOT_ALLOWED


async def test_publish_run_refuses_without_a_publish_token() -> None:
    settings = publish_settings(publish_github_token=None)

    with pytest.raises(AppError) as caught:
        await publish_run(NO_ENGINE, None, make_publication(), settings, Checkpoints().save)

    assert caught.value.code == ErrorCode.PUBLISH_NO_ACCESS
