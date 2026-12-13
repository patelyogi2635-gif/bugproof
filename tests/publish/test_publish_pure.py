from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.publish.controller import (
    PR_BODY_LIMIT,
    build_commit_message,
    build_plan,
    build_pr_body,
    check_approval_token,
    check_paths,
    completion_status,
    ensure_publish_allowed,
    is_plain_path,
    is_repo_allowed,
    pace_write,
    parse_base_tree,
    parse_identity,
    parse_repo_access,
    plain_line,
    publish_branch,
    replay_fixes,
    repro_path,
)
from app.publish.model import BaseTree, TreeEntry, WritePacer
from app.runs.model import RunStatus
from tests.publish.github_fake import (
    APPROVAL_TOKEN,
    FULL_NAME,
    RUN_ID,
    SOURCE,
    SOURCE_PATH,
    FakeClock,
    fake_sleeper,
    make_fix,
    make_run,
    publish_settings,
)

SECOND_SEARCH = 'raise ValueError("size must be at least 1")'
SECOND_REPLACE = 'raise ValueError(f"size must be at least 1, got {size}")'


def tree_of(*paths: str, mode: str = "100644") -> BaseTree:
    entries = {path: TreeEntry(path=path, mode=mode, type="blob", sha="a" * 40) for path in paths}
    return BaseTree(sha="c" * 40, entries=entries)


def app_error(call: Any, *args: Any) -> AppError:
    with pytest.raises(AppError) as caught:
        call(*args)
    return caught.value


def test_branch_name() -> None:
    assert publish_branch(RUN_ID) == f"bugproof/{RUN_ID}"


def test_allowlist_ignores_letter_case() -> None:
    settings = publish_settings(publish_allowed_repos=("Octo/Demo",))

    assert is_repo_allowed("octo/demo", settings)
    assert not is_repo_allowed("octo/demo2", settings)


def test_disabled_is_refused_first() -> None:
    error = app_error(ensure_publish_allowed, FULL_NAME, Settings(_env_file=None))

    assert error.code == ErrorCode.PUBLISH_DISABLED


def test_not_allowlisted_is_refused() -> None:
    error = app_error(ensure_publish_allowed, "octo/other", publish_settings())

    assert error.code == ErrorCode.REPO_NOT_ALLOWED


@pytest.mark.parametrize("provided", [None, "", "wrong-token-0123456789", APPROVAL_TOKEN + "x", APPROVAL_TOKEN[:-1]])
def test_missing_or_wrong_approval_token_is_unauthorized(provided: str | None) -> None:
    error = app_error(check_approval_token, provided, publish_settings())

    assert error.code == ErrorCode.UNAUTHORIZED
    assert APPROVAL_TOKEN not in str(error.details) and APPROVAL_TOKEN not in error.message


def test_correct_approval_token_passes() -> None:
    check_approval_token(APPROVAL_TOKEN, publish_settings())


def test_non_ascii_token_is_compared_safely() -> None:
    error = app_error(check_approval_token, "ü" * 20, publish_settings())

    assert error.code == ErrorCode.UNAUTHORIZED


def test_approval_token_check_when_disabled_is_publish_disabled() -> None:
    error = app_error(check_approval_token, APPROVAL_TOKEN, publish_settings(publish_enabled=False))

    assert error.code == ErrorCode.PUBLISH_DISABLED


def test_publishing_needs_an_approval_token() -> None:
    with pytest.raises(ValidationError, match="publish_approval_token is required"):
        Settings(_env_file=None, publish_enabled=True)


def test_short_approval_token_is_rejected_without_echoing_it() -> None:
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, publish_approval_token="short-secret")

    assert "at least 16 characters" in str(caught.value)
    assert "short-secret" not in str(caught.value)


def test_validation_errors_never_echo_other_secrets() -> None:
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, groq_api_key="gsk_secret_value_123", worker_lease_s=1.0)

    assert "gsk_secret_value_123" not in str(caught.value)


@pytest.mark.parametrize("name", ["octo", "octo/demo/x", "-octo/demo", "octo/..", "https://github.com/octo/demo"])
def test_allowlist_entries_must_be_owner_slash_name(name: str) -> None:
    with pytest.raises(ValidationError, match="owner/name"):
        Settings(_env_file=None, publish_allowed_repos=(name,))


def test_publishing_is_off_by_default() -> None:
    settings = Settings(_env_file=None)

    assert (settings.publish_enabled, settings.publish_allowed_repos, settings.publish_write_interval_s) == (
        False,
        (),
        1.0,
    )


@pytest.mark.parametrize(
    ("fixed", "settings_overrides", "expected"),
    [
        (1, {}, RunStatus.AWAITING_APPROVAL),
        (0, {}, RunStatus.DONE),
        (2, {"publish_enabled": False}, RunStatus.DONE),
        (2, {"publish_allowed_repos": ("octo/other",)}, RunStatus.DONE),
    ],
)
def test_completion_status(fixed: int, settings_overrides: dict[str, Any], expected: RunStatus) -> None:
    assert completion_status(fixed, FULL_NAME, publish_settings(**settings_overrides)) == expected


async def test_writes_are_paced_by_the_interval() -> None:
    clock = FakeClock()
    pacer = WritePacer()
    settings = publish_settings(publish_write_interval_s=1.5)
    sleep = fake_sleeper(clock)

    await pace_write(pacer, settings, lambda: clock.now, sleep)
    clock.now += 0.5
    await pace_write(pacer, settings, lambda: clock.now, sleep)
    clock.now += 2.0
    await pace_write(pacer, settings, lambda: clock.now, sleep)

    assert clock.sleeps == [1.0]


async def test_zero_interval_never_sleeps() -> None:
    clock = FakeClock()
    pacer = WritePacer()
    settings = publish_settings(publish_write_interval_s=0.0)

    for _ in range(3):
        await pace_write(pacer, settings, lambda: clock.now, fake_sleeper(clock))

    assert clock.sleeps == []


def test_replay_applies_fixes_in_order_and_checks_each_diff() -> None:
    first = make_fix(seq=1)
    after_first = SOURCE.replace("len(items) - size + 1", "len(items)")
    second = make_fix(seq=2, search=SECOND_SEARCH, replace=SECOND_REPLACE, source=after_first)

    changed = replay_fixes({SOURCE_PATH: SOURCE}, [first, second])

    assert changed == {SOURCE_PATH: after_first.replace(SECOND_SEARCH, SECOND_REPLACE)}


def test_replay_in_the_wrong_order_is_refused() -> None:
    after_first = SOURCE.replace("len(items) - size + 1", "len(items)")
    second = make_fix(seq=2, search=SECOND_SEARCH, replace=SECOND_REPLACE, source=after_first)

    error = app_error(replay_fixes, {SOURCE_PATH: SOURCE}, [second, make_fix(seq=1)])

    assert error.code == ErrorCode.PUBLISH_CONFLICT and error.details["seq"] == 2


def test_replay_refuses_a_result_that_does_not_parse() -> None:
    broken = make_fix(replace="len(items")

    error = app_error(replay_fixes, {SOURCE_PATH: SOURCE}, [broken])

    assert error.message == "A fixed file does not parse"


def test_replay_refuses_an_invalid_stored_edit() -> None:
    bad = make_fix().model_copy(update={"edits": [{"file": SOURCE_PATH}]})

    error = app_error(replay_fixes, {SOURCE_PATH: SOURCE}, [bad])

    assert error.message == "A stored edit is invalid"


@pytest.mark.parametrize(
    ("path", "plain"),
    [
        ("a/b.py", True),
        ("../x.py", False),
        ("/etc/x.py", False),
        ("a\\b.py", False),
        ("a//b.py", False),
        ("a/./b.py", False),
        ("", False),
    ],
)
def test_plain_paths(path: str, plain: bool) -> None:
    assert is_plain_path(path) is plain


@pytest.mark.parametrize(
    ("file", "tree"),
    [
        ("../seeded/chunks.py", tree_of("../seeded/chunks.py")),
        ("README.md", tree_of("README.md")),
        ("seeded/missing.py", tree_of(SOURCE_PATH)),
        (SOURCE_PATH, tree_of(SOURCE_PATH, mode="120000")),
        ("tests/bugproof/test_x.py", tree_of("tests/bugproof/test_x.py")),
    ],
)
def test_check_paths_refuses_unsafe_edits(file: str, tree: BaseTree) -> None:
    fix = make_fix().model_copy(update={"edits": [{"file": file, "search": "a", "replace": "b"}]})

    error = app_error(check_paths, [fix], tree)

    assert error.code == ErrorCode.PUBLISH_CONFLICT


def test_check_paths_lists_each_source_once() -> None:
    assert check_paths([make_fix(seq=1), make_fix(seq=2)], tree_of(SOURCE_PATH)) == [SOURCE_PATH]


def test_repro_paths_live_under_tests_bugproof() -> None:
    assert repro_path(12) == "tests/bugproof/test_bugproof_12.py"


def test_plain_line_defuses_mentions_and_issue_links() -> None:
    line = plain_line("fixes @alice and #12\nnext\x07line")

    assert line == "fixes @​alice and #​12 next line"


def test_commit_message_lists_each_fix() -> None:
    message = build_commit_message(make_run(), [make_fix(seq=1), make_fix(seq=2)])

    assert message.startswith("BugProof: fix 2 confirmed bugs\n\n")
    assert message.count("\n- seeded/chunks.py: chunk: the last partial chunk is dropped") == 2
    assert message.endswith("Repro tests: tests/bugproof/\n")


def test_pr_body_is_capped_at_githubs_limit() -> None:
    body = build_pr_body(make_run(), "x" * (PR_BODY_LIMIT + 100))

    assert len(body) == PR_BODY_LIMIT and body.endswith("_The body was cut to fit GitHub's limit._\n")


def test_plan_holds_the_fixed_files_and_one_repro_per_fix() -> None:
    plan = build_plan(
        make_run(), [make_fix(seq=4)], {SOURCE_PATH: SOURCE}, tree_of(SOURCE_PATH), "r", publish_settings()
    )

    assert [(item.path, item.mode) for item in plan.files] == [(SOURCE_PATH, "100644"), (repro_path(4), "100644")]
    assert plan.pr_title == "BugProof: fix 1 confirmed bug"


def test_plan_refuses_too_many_files() -> None:
    error = app_error(
        build_plan,
        make_run(),
        [make_fix(seq=1)],
        {SOURCE_PATH: SOURCE},
        tree_of(SOURCE_PATH),
        "r",
        publish_settings(publish_max_files=1),
    )

    assert error.code == ErrorCode.PUBLISH_CONFLICT and error.details == {"files": 2, "max": 1}


def test_plan_keeps_an_executable_mode() -> None:
    plan = build_plan(
        make_run(), [make_fix()], {SOURCE_PATH: SOURCE}, tree_of(SOURCE_PATH, mode="100755"), "r", publish_settings()
    )

    assert plan.files[0].mode == "100755"


@pytest.mark.parametrize(
    "data", [None, {}, {"full_name": "a/b"}, {"full_name": "a/b", "default_branch": None, "permissions": {}}]
)
def test_unexpected_repository_data_is_upstream_failed(data: Any) -> None:
    assert app_error(parse_repo_access, data).code == ErrorCode.UPSTREAM_FAILED


def test_missing_permissions_means_no_push() -> None:
    access = parse_repo_access({"full_name": "a/b", "default_branch": "main"})

    assert access.can_push is False


@pytest.mark.parametrize("data", [None, {}, {"login": "", "id": 1}, {"login": "a", "id": "1"}])
def test_unexpected_user_data_is_upstream_failed(data: Any) -> None:
    assert app_error(parse_identity, data).code == ErrorCode.UPSTREAM_FAILED


def test_unexpected_tree_is_upstream_failed() -> None:
    assert app_error(parse_base_tree, {"sha": "c" * 40, "tree": [{"path": "x"}]}).code == ErrorCode.UPSTREAM_FAILED
