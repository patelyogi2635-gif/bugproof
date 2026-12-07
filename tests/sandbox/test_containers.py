import json
from pathlib import Path

import pytest

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.sandbox import controller
from app.sandbox.controller import (
    is_daemon_down,
    is_network_isolated,
    isolate,
    parse_container_lines,
    parse_image_info,
    parse_oom_kills,
    plan_container_cleanup,
    trim_for_storage,
)
from app.sandbox.model import (
    BaselineStatus,
    ContainerInfo,
    InstallPlan,
    SandboxReport,
    TestCaseResult,
    TestOutcome,
)

NOW = 1_700_000_000
PLAN_WITH_NETWORK = InstallPlan(python="3.13", venv_argv=["uv"], install_argv=["uv", "pip", "install", "."])
PLAN_OFFLINE = InstallPlan(python="3.13", venv_argv=["uv"])


def test_parse_container_lines() -> None:
    text = (
        "bugproof-sbx-a-1\trun-a\t1700000000\tff01\n"
        "bugproof-sbx-b-2\t\tnot-a-number\t\n"
        "bugproof-sbx-c-3\trun-c\t5\n"
        "other-container\tx\t1\tab\n"
    )

    assert parse_container_lines(text) == [
        ContainerInfo(name="bugproof-sbx-a-1", run_id="run-a", created_epoch=1_700_000_000, attempt="ff01"),
        ContainerInfo(name="bugproof-sbx-b-2", run_id=None, created_epoch=None, attempt=None),
        ContainerInfo(name="bugproof-sbx-c-3", run_id="run-c", created_epoch=5, attempt=None),
    ]


def report_with(outcomes: list[TestOutcome]) -> SandboxReport:
    tests = [TestCaseResult(nodeid=f"t{index}", outcome=outcome) for index, outcome in enumerate(outcomes)]
    return SandboxReport(
        status=BaselineStatus.FAILED, image_id="sha256:x", container="c", total=len(tests), tests=tests
    )


def test_trim_keeps_failures_first_in_original_order() -> None:
    p, f, e, s = TestOutcome.PASSED, TestOutcome.FAILED, TestOutcome.ERROR, TestOutcome.SKIPPED
    report = report_with([p, p, f, s, p, e, p])

    trimmed = trim_for_storage(report, 3)

    assert [case.nodeid for case in trimmed.tests] == ["t2", "t3", "t5"]
    assert trimmed.tests_truncated
    assert trimmed.total == 7


def test_trim_leaves_a_small_report_alone() -> None:
    report = report_with([TestOutcome.PASSED, TestOutcome.FAILED])

    assert trim_for_storage(report, 2) is report


def test_cleanup_removes_old_and_unlabelled_containers_only(settings: Settings) -> None:
    max_age = settings.sandbox_container_max_age_s
    containers = [
        ContainerInfo(name="old", created_epoch=NOW - max_age - 1),
        ContainerInfo(name="fresh", created_epoch=NOW - 10),
        ContainerInfo(name="edge", created_epoch=NOW - max_age),
        ContainerInfo(name="unknown", created_epoch=None),
    ]

    assert plan_container_cleanup(containers, NOW, settings) == ["old", "unknown"]


@pytest.mark.parametrize(
    ("stderr", "down"),
    [
        ("Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?", True),
        ("failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine", True),
        ("error during connect: Get http://...", True),
        ("Error response from daemon: No such container: x", False),
        ("", False),
    ],
)
def test_daemon_down_detection(stderr: str, down: bool) -> None:
    assert is_daemon_down(stderr) is down


def test_parse_oom_kills() -> None:
    assert parse_oom_kills("low 0\nhigh 0\nmax 37\noom 1\noom_kill 2\noom_group_kill 0\n") == 2
    assert parse_oom_kills("garbage") == 0


@pytest.mark.parametrize(
    ("text", "isolated"),
    [
        ("{}", True),
        ("null", True),
        ("", True),
        ('{"none": {"NetworkID": "x"}}', True),
        ('{"bridge": {}}', False),
        ('{"none": {}, "bugproof-sandbox-install": {}}', False),
        ("not json", False),
        ("[]", False),
    ],
)
def test_network_isolation_check(text: str, isolated: bool) -> None:
    assert is_network_isolated(text) is isolated


def image_json(labels: dict[str, str], image_id: str = "sha256:" + "b" * 64) -> str:
    return json.dumps({"Id": image_id, "Config": {"Labels": labels}})


def test_image_info_matches_settings(settings: Settings) -> None:
    info = parse_image_info(image_json({"bugproof.pythons": "3.12,3.13", "bugproof.image_version": "1"}), settings)

    assert info.pythons == ("3.12", "3.13")


@pytest.mark.parametrize(
    "labels",
    [
        {"bugproof.pythons": "3.13", "bugproof.image_version": "1"},
        {"bugproof.pythons": "3.12,3.13", "bugproof.image_version": "0"},
        {},
    ],
)
def test_image_info_mismatch(settings: Settings, labels: dict[str, str]) -> None:
    with pytest.raises(AppError) as caught:
        parse_image_info(image_json(labels), settings)
    assert caught.value.code == ErrorCode.SANDBOX_FAILED
    assert caught.value.details["reason"] == "image_mismatch"


def test_pinned_image_id_must_match(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, workspace_root=tmp_path, sandbox_image_id="sha256:" + "c" * 64)
    labels = {"bugproof.pythons": "3.12,3.13", "bugproof.image_version": "1"}

    with pytest.raises(AppError):
        parse_image_info(image_json(labels), settings)


def test_unreadable_image_metadata(settings: Settings) -> None:
    with pytest.raises(AppError):
        parse_image_info("[not, an, object]", settings)


@pytest.fixture
def docker_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    async def fake_control(args: list[str], settings: Settings, reason: str, stdin_path: Path | None = None) -> str:
        calls.append(args)
        return "{}" if args[0] == "inspect" else ""

    async def fake_docker(args: list[str], settings: Settings, **kwargs: object) -> None:
        calls.append(args)

    monkeypatch.setattr(controller, "docker_control", fake_control)
    monkeypatch.setattr(controller, "docker", fake_docker)
    return calls


async def test_isolate_disconnects_checks_then_kills_leftovers(settings: Settings, docker_calls: list) -> None:
    await isolate("box", PLAN_WITH_NETWORK, settings)

    assert [call[0] for call in docker_calls] == ["network", "inspect", "exec"]
    assert docker_calls[0] == ["network", "disconnect", "bugproof-sandbox-install", "box"]
    assert docker_calls[2] == ["exec", "--user", "10001:10001", "box", "sh", "-c", "kill -9 -1"]


async def test_isolate_without_install_still_checks_and_kills(settings: Settings, docker_calls: list) -> None:
    await isolate("box", PLAN_OFFLINE, settings)

    assert [call[0] for call in docker_calls] == ["inspect", "exec"]


async def test_isolate_refuses_a_container_that_kept_its_network(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def still_connected(args: list[str], settings: Settings, reason: str, stdin_path: Path | None = None) -> str:
        return '{"bugproof-sandbox-install": {}}' if args[0] == "inspect" else ""

    monkeypatch.setattr(controller, "docker_control", still_connected)

    with pytest.raises(AppError) as caught:
        await isolate("box", PLAN_WITH_NETWORK, settings)
    assert caught.value.details == {"reason": "network_not_removed"}
