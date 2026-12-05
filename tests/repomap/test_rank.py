from app.core.config import Settings
from app.repomap.controller import count_fan_in, find_tested, min_max, rank_hotspots
from app.repomap.model import FileOutline


def make(
    path: str, complexity: int = 0, code_lines: int = 10, imports: list[str] | None = None, is_test: bool = False
) -> FileOutline:
    return FileOutline(
        path=path,
        lines=code_lines,
        code_lines=code_lines,
        complexity=complexity,
        is_test=is_test,
        has_syntax_errors=False,
        imports=imports or [],
    )


def test_min_max_scales_to_unit_range() -> None:
    assert min_max([2.0, 4.0, 6.0]) == [0.0, 0.5, 1.0]


def test_min_max_all_equal_or_empty_gives_zeros() -> None:
    assert min_max([3.0, 3.0]) == [0.0, 0.0]
    assert min_max([]) == []


def test_fan_in_ignores_test_files() -> None:
    files = [
        make("pkg/a.py", imports=["pkg/utils.py"]),
        make("pkg/b.py", imports=["pkg/utils.py", "pkg/a.py"]),
        make("tests/test_a.py", imports=["pkg/a.py", "pkg/utils.py"], is_test=True),
    ]

    assert count_fan_in(files) == {"pkg/utils.py": 2, "pkg/a.py": 1}


def test_tested_by_import_or_by_name() -> None:
    files = [
        make("pkg/a.py"),
        make("pkg/b.py"),
        make("pkg/c.py"),
        make("pkg/__init__.py"),
        make("tests/test_a.py", imports=["pkg/a.py"], is_test=True),
        make("tests/b_test.py", is_test=True),
        make("tests/test___init__.py", is_test=True),
    ]

    assert find_tested(files) == {"pkg/a.py", "pkg/b.py"}


def test_ranking_orders_by_weighted_signals(settings: Settings) -> None:
    files = [
        make("pkg/simple.py", complexity=0, code_lines=10, imports=["pkg/utils.py"]),
        make("pkg/complex.py", complexity=40, code_lines=300, imports=["pkg/utils.py"]),
        make("pkg/utils.py", complexity=4, code_lines=40),
        make("tests/test_utils.py", imports=["pkg/utils.py"], is_test=True),
    ]

    ranked = rank_hotspots(files, settings)

    assert [hotspot.path for hotspot in ranked] == ["pkg/complex.py", "pkg/utils.py", "pkg/simple.py"]
    assert [hotspot.score for hotspot in ranked] == [0.7, 0.3503, 0.2]
    complex_spot, utils_spot, simple_spot = ranked
    assert complex_spot.reasons == ["complexity 40", "untested", "300 lines"]
    assert utils_spot.reasons == ["imported by 2", "complexity 4", "40 lines"]
    assert (utils_spot.fan_in, utils_spot.tested) == (2, True)
    assert simple_spot.reasons == ["untested", "10 lines"]


def test_test_files_are_never_hotspots(settings: Settings) -> None:
    files = [make("tests/test_x.py", complexity=99, is_test=True), make("pkg/x.py")]

    assert [hotspot.path for hotspot in rank_hotspots(files, settings)] == ["pkg/x.py"]


def test_identical_files_tie_break_by_path(settings: Settings) -> None:
    files = [make("pkg/c.py"), make("pkg/a.py"), make("pkg/b.py")]

    ranked = rank_hotspots(files, settings)

    assert [hotspot.path for hotspot in ranked] == ["pkg/a.py", "pkg/b.py", "pkg/c.py"]
    assert {hotspot.score for hotspot in ranked} == {0.0}


def test_weights_come_from_settings() -> None:
    settings = Settings(
        _env_file=None,
        repomap_weight_complexity=0.0,
        repomap_weight_fan_in=0.0,
        repomap_weight_untested=0.0,
        repomap_weight_size=1.0,
    )
    files = [make("pkg/big.py", complexity=0, code_lines=500), make("pkg/branchy.py", complexity=50, code_lines=5)]

    assert [hotspot.path for hotspot in rank_hotspots(files, settings)] == ["pkg/big.py", "pkg/branchy.py"]


def test_no_source_files_gives_no_hotspots(settings: Settings) -> None:
    assert rank_hotspots([make("tests/test_a.py", is_test=True)], settings) == []
