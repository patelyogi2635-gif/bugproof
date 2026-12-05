import asyncio
import shutil
from pathlib import Path

import pytest

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.repomap.controller import build_repo_map, dump_repo_map, map_repo, render_repo_map
from app.repomap.model import SkipReason

FIXTURE = Path(__file__).parent / "fixtures" / "sample_repo"
GOLDEN_DIR = Path(__file__).parent / "golden"
SMALL_BUDGET = 150


def check_golden(name: str, actual: str, update: bool) -> None:
    path = GOLDEN_DIR / name
    if update:
        GOLDEN_DIR.mkdir(exist_ok=True)
        path.write_bytes(actual.encode())
        return
    assert path.exists(), f"missing golden file {name}; run: uv run pytest tests/repomap/test_golden.py --update-golden"
    assert actual.encode() == path.read_bytes(), f"{name} changed; review the diff, then rerun with --update-golden"


def copy_fixture(target: Path) -> Path:
    shutil.copytree(FIXTURE, target)
    return target


def test_map_matches_golden_json(settings: Settings, update_golden: bool) -> None:
    check_golden("sample_repo.json", dump_repo_map(build_repo_map(FIXTURE, settings)), update_golden)


def test_render_matches_golden_text(settings: Settings, update_golden: bool) -> None:
    repo_map = build_repo_map(FIXTURE, settings)

    check_golden(
        "sample_repo.txt", render_repo_map(repo_map, settings.repomap_token_budget, settings).text, update_golden
    )
    check_golden("sample_repo.small.txt", render_repo_map(repo_map, SMALL_BUDGET, settings).text, update_golden)


def test_fixture_map_content(settings: Settings) -> None:
    repo_map = build_repo_map(FIXTURE, settings)
    files = {outline.path: outline for outline in repo_map.files}

    assert repo_map.hotspots[0].path == "pkg/core.py"
    assert "pkg/messages_pb2.py" not in files
    assert [(item.path, item.reason) for item in repo_map.skipped] == [("pkg/messages_pb2.py", SkipReason.GENERATED)]
    assert files["pkg/broken.py"].has_syntax_errors is True
    assert {symbol.name for symbol in files["pkg/broken.py"].symbols} >= {"before", "StillParsed", "after"}
    assert files["pkg/core.py"].imports == ["pkg/formats/json_format.py", "pkg/utils.py"]
    assert files["pkg/formats/json_format.py"].imports == ["pkg/utils.py"]
    assert files["pkg/cli.py"].imports == ["pkg/core.py"]
    assert files["tests/test_utils.py"].is_test is True
    assert repo_map.external_dependencies == ["click", "orjson", "requests"]
    assert next(hotspot for hotspot in repo_map.hotspots if hotspot.path == "pkg/utils.py").tested is True


def test_same_output_from_different_locations(settings: Settings, tmp_path: Path) -> None:
    first = build_repo_map(copy_fixture(tmp_path / "a" / "repo"), settings)
    second = build_repo_map(copy_fixture(tmp_path / "somewhere" / "else" / "repo"), settings)

    assert dump_repo_map(first) == dump_repo_map(second) == dump_repo_map(build_repo_map(FIXTURE, settings))


def test_crlf_checkout_gives_the_same_map(settings: Settings, tmp_path: Path) -> None:
    repo = copy_fixture(tmp_path / "repo")
    for path in repo.rglob("*.py"):
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))

    assert dump_repo_map(build_repo_map(repo, settings)) == dump_repo_map(build_repo_map(FIXTURE, settings))


def test_vendored_folders_do_not_change_the_map(settings: Settings, tmp_path: Path) -> None:
    repo = copy_fixture(tmp_path / "repo")
    for folder in (".venv/lib/site-packages/dep", "node_modules/x", "build/lib/pkg", "pkg.egg-info"):
        (repo / folder).mkdir(parents=True)
        (repo / folder / "module.py").write_text("def vendored():\n    pass\n")

    assert dump_repo_map(build_repo_map(repo, settings)) == dump_repo_map(build_repo_map(FIXTURE, settings))


def test_limits_skip_files_without_failing(tmp_path: Path) -> None:
    repo = copy_fixture(tmp_path / "repo")
    (repo / "pkg" / "huge.py").write_text("x = 1\n" * 1000)
    (repo / "pkg" / "binary.py").write_bytes(b"x = 1\x00\n")
    (repo / "pkg" / "latin.py").write_bytes(b"name = '\xe9'\n")
    settings = Settings(_env_file=None, repomap_max_file_bytes=4000, repomap_max_files=9)

    repo_map = build_repo_map(repo, settings)

    reasons = {item.path: item.reason for item in repo_map.skipped}
    assert reasons == {
        "pkg/binary.py": SkipReason.BINARY,
        "pkg/huge.py": SkipReason.TOO_LARGE,
        "pkg/latin.py": SkipReason.DECODE_ERROR,
        "pkg/messages_pb2.py": SkipReason.FILE_LIMIT,
        "pkg/utils.py": SkipReason.FILE_LIMIT,
        "tests/test_utils.py": SkipReason.FILE_LIMIT,
    }
    assert repo_map.stats.python_files == 12
    assert repo_map.stats.skipped_files == len(repo_map.skipped)
    assert repo_map.stats.parsed_files + repo_map.stats.skipped_files == 12


def test_hotspot_count_is_capped(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, repomap_max_hotspots=2)

    repo_map = build_repo_map(FIXTURE, settings)

    assert len(repo_map.hotspots) == 2


@pytest.mark.parametrize("make_target", [lambda base: base / "missing", lambda base: base / "file.py"])
def test_missing_or_non_folder_root_fails_cleanly(settings: Settings, tmp_path: Path, make_target) -> None:
    target = make_target(tmp_path)
    if target.suffix:
        target.write_text("x = 1\n")

    with pytest.raises(AppError) as error:
        build_repo_map(target, settings)

    assert error.value.code is ErrorCode.REPO_MAP_FAILED
    assert error.value.details == {"reason": "not_a_directory"}
    assert str(tmp_path) not in error.value.message


async def test_map_repo_matches_the_blocking_build(settings: Settings) -> None:
    assert await map_repo(FIXTURE, settings) == build_repo_map(FIXTURE, settings)


async def test_concurrent_maps_are_isolated(settings: Settings, tmp_path: Path) -> None:
    repos = [copy_fixture(tmp_path / f"repo{index}") for index in range(5)]

    results = await asyncio.gather(*(map_repo(repo, settings) for repo in repos))

    expected = dump_repo_map(build_repo_map(FIXTURE, settings))
    assert all(dump_repo_map(result) == expected for result in results)
