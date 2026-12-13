import os
from functools import cache
from pathlib import Path

import pytest

from app.agent.controller import check_evidence, module_names, prepare_hypotheses, static_problems
from app.agent.model import BugHypothesis, Evidence
from app.core.config import Settings
from app.repomap.model import RepoMap
from tests.agent.fakes import (
    CHUNK_HYPOTHESIS,
    CHUNK_REPRO,
    IMPORT_ERROR_REPRO,
    SEEDED,
    MemoryStore,
    agent_settings,
    build_context,
    hypothesis_with,
    scripted_runner,
    seeded_map,
)

CHUNK = BugHypothesis.model_validate(CHUNK_HYPOTHESIS)


@cache
def local_settings() -> Settings:
    return agent_settings()


@cache
def local_map() -> RepoMap:
    return seeded_map(local_settings())


def problems(code: str, hypothesis: BugHypothesis = CHUNK) -> list[str]:
    return static_problems(code, hypothesis, local_map(), local_settings())


def test_module_names_skip_test_files() -> None:
    names = module_names(local_map())

    assert names["seeded/chunks.py"] == "seeded.chunks"
    assert not any(path.startswith("tests/") for path in names)


def test_good_repro_passes_the_static_checks() -> None:
    assert problems(CHUNK_REPRO) == []


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("def test_x(:\n", "syntax error"),
        ("from seeded.chunks import chunk\n", "no top-level test function"),
        ("import json\n\ndef test_x():\n    assert json\n", "does not import any module"),
        ("import pytest\nfrom seeded import chunks\n\ndef test_x():\n    pytest.fail('x')\n", "pytest.fail"),
        (
            "import pytest\nfrom seeded import chunks\n\n@pytest.mark.skip\ndef test_x():\n    pass\n",
            "pytest.skip",
        ),
        ("from seeded import chunks\n\ndef test_x():\n    assert False\n", "constant false"),
        ("from seeded import chunks\n\ndef test_x():\n    raise AssertionError('x')\n", "AssertionError directly"),
        ("import sys\nfrom seeded import chunks\n\ndef test_x():\n    sys.exit(1)\n", "sys.exit"),
        ("import os\nfrom seeded import chunks\n\ndef test_x():\n    os._exit(1)\n", "os._exit"),
        (
            "from seeded.chunks import chunk\n\ndef test_x():\n    assert chunk([1], 1) == [[2]]\n",
            "BUGPROOF_ACTUAL",
        ),
        ("x = 1\n" * 2000, "longer than"),
    ],
)
def test_static_checks_refuse_tests_that_prove_nothing(code: str, expected: str) -> None:
    found = problems(code)

    assert any(expected in problem for problem in found), found


def test_too_many_test_functions() -> None:
    code = "from seeded import chunks\n" + "".join(f"\ndef test_{i}():\n    assert chunks\n" for i in range(4))

    assert any("more than 3" in problem for problem in problems(code))


def test_raises_prediction_needs_no_marker() -> None:
    hypothesis = BugHypothesis.model_validate(hypothesis_with(predicted_actual={"kind": "raises", "value": "KeyError"}))
    code = "from seeded.chunks import chunk\n\ndef test_x():\n    chunk([], 0)\n"

    assert problems(code, hypothesis) == []


def test_import_error_repro_passes_static_checks_but_fails_later() -> None:
    assert problems(IMPORT_ERROR_REPRO) == []


def context():
    ctx, _ = build_context({}, scripted_runner({}, []), MemoryStore(), local_settings())
    return ctx


def with_evidence(*items: dict, hypothesis: BugHypothesis = CHUNK) -> BugHypothesis:
    return hypothesis.model_copy(update={"evidence": [Evidence.model_validate(item) for item in items]})


def cite(kind: str, line: int, file: str = "seeded/chunks.py") -> dict:
    return {"kind": kind, "file": file, "line": line, "explanation": "x"}


def test_evidence_keeps_the_repositorys_own_text() -> None:
    check = check_evidence(context(), CHUNK)

    assert check is not None and check.dropped == 0
    assert check.kept[0].cited_text is not None
    assert check.kept[0].cited_text.startswith("The last list holds the remaining items")


@pytest.mark.parametrize(
    "evidence",
    [
        {"kind": "docstring", "file": "seeded/chunks.py", "line": 3, "explanation": "blank line"},
        {"kind": "docstring", "file": "seeded/chunks.py", "line": 999, "explanation": "past the end"},
        {"kind": "test", "file": "../outside.py", "line": 1, "explanation": "escape"},
        {"kind": "readme", "file": "missing.md", "line": 1, "explanation": "missing"},
        {"kind": "comment", "file": "seeded/__init__.py", "line": 1, "explanation": "empty file"},
    ],
)
def test_bad_citations_reject_the_evidence(evidence: dict) -> None:
    assert check_evidence(context(), with_evidence(evidence)) is None


def test_one_missing_citation_rejects_all_evidence() -> None:
    assert check_evidence(context(), with_evidence(cite("docstring", 4), cite("docstring", 3))) is None


def test_language_rule_needs_no_file() -> None:
    rule = {"kind": "language_rule", "rule": "range end is exclusive", "explanation": "range(0, n) stops at n - 1"}

    check = check_evidence(context(), with_evidence(rule))

    assert check is not None and check.kept[0].cited_text is None


@pytest.mark.parametrize(
    "evidence",
    [
        cite("docstring", 15),
        cite("comment", 15),
        cite("type_hint", 15),
        cite("readme", 15),
        cite("docstring", 13),
        cite("comment", 14),
        cite("test", 13),
        cite("docstring", 1),
    ],
)
def test_implementation_code_is_never_evidence(evidence: dict) -> None:
    check = check_evidence(context(), with_evidence(evidence))

    assert check is not None and (check.kept, check.dropped) == ([], 1)


def test_the_suspected_line_is_dropped_even_when_it_is_documentation() -> None:
    hypothesis = CHUNK.model_copy(update={"line": 4})

    check = check_evidence(context(), with_evidence(cite("docstring", 4), hypothesis=hypothesis))

    assert check is not None and (check.kept, check.dropped) == ([], 1)


def test_good_evidence_is_kept_and_code_evidence_dropped() -> None:
    check = check_evidence(context(), with_evidence(cite("docstring", 4), cite("docstring", 15)))

    assert check is not None and check.dropped == 1
    assert [(item.kind, item.line) for item in check.kept] == [("docstring", 4)]


def test_existing_tests_are_evidence() -> None:
    check = check_evidence(context(), with_evidence(cite("test", 5, "tests/test_chunks.py")))

    assert check is not None and check.dropped == 0 and check.kept[0].line == 5


AREA = """def area(width: float, height: float) -> float:  # never negative
    \"\"\"Return the area of a rectangle.\"\"\"
    # the area is width times height
    label = "# not a comment"
    return width + height
"""


def area_context(tmp_path: Path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "area.py").write_text(AREA, encoding="utf-8")
    (tmp_path / "README.md").write_text("# Area\n\nArea is width times height.\n", encoding="utf-8")
    return context().model_copy(update={"repo_dir": tmp_path})


AREA_BUG = CHUNK.model_copy(update={"file": "pkg/area.py", "line": 5, "function": "area"})


@pytest.mark.parametrize(
    ("evidence", "kept"),
    [
        (cite("type_hint", 1, "pkg/area.py"), True),
        (cite("comment", 1, "pkg/area.py"), True),
        (cite("docstring", 2, "pkg/area.py"), True),
        (cite("comment", 3, "pkg/area.py"), True),
        (cite("readme", 3, "./pkg/area.py"), True),
        (cite("readme", 3, "README.md"), True),
        (cite("comment", 4, "pkg/area.py"), False),
        (cite("type_hint", 4, "pkg/area.py"), False),
        (cite("docstring", 5, "pkg/area.py"), False),
        (cite("comment", 5, "pkg\\area.py"), False),
    ],
)
def test_each_kind_must_match_its_line(tmp_path: Path, evidence: dict, kept: bool) -> None:
    check = check_evidence(area_context(tmp_path), with_evidence(evidence, hypothesis=AREA_BUG))

    assert check is not None and (len(check.kept), check.dropped) == ((1, 0) if kept else (0, 1))


def test_a_backslash_evidence_path_is_read_like_a_slash_path(tmp_path: Path) -> None:
    check = check_evidence(
        area_context(tmp_path), with_evidence(cite("docstring", 2, "pkg\\area.py"), hypothesis=AREA_BUG)
    )

    assert check is not None and check.dropped == 0
    assert check.kept[0].cited_text == '"""Return the area of a rectangle."""'


def test_the_suspected_line_is_dropped_whatever_slashes_the_hypothesis_uses(tmp_path: Path) -> None:
    hypothesis = AREA_BUG.model_copy(update={"file": "pkg\\area.py", "line": 2})

    check = check_evidence(
        area_context(tmp_path), with_evidence(cite("docstring", 2, "./pkg/area.py"), hypothesis=hypothesis)
    )

    assert check is not None and (check.kept, check.dropped) == ([], 1)


@pytest.mark.parametrize("path", ["C:\\x", "/etc/passwd", "..\\x", "pkg\\..\\..\\x.py", "C:pkg\\area.py"])
def test_unsafe_evidence_paths_reject_the_hypothesis(tmp_path: Path, path: str) -> None:
    assert (
        check_evidence(area_context(tmp_path), with_evidence(cite("docstring", 2, path), hypothesis=AREA_BUG)) is None
    )


def test_hypothesis_paths_are_normalized_before_they_are_kept() -> None:
    records, dropped = prepare_hypotheses(
        [
            CHUNK.model_copy(update={"file": "seeded\\chunks.py"}),
            CHUNK.model_copy(update={"file": "./seeded/chunks.py"}),
            CHUNK.model_copy(update={"file": "..\\seeded\\chunks.py", "claim": "other"}),
            CHUNK.model_copy(update={"file": "C:\\seeded\\chunks.py", "claim": "third"}),
        ],
        local_map(),
        8,
    )

    assert [record.hypothesis.file for record in records] == ["seeded/chunks.py"]
    assert records[0].fingerprint == prepare_hypotheses([CHUNK], local_map(), 8)[0][0].fingerprint
    assert dropped == 3


def test_a_file_that_does_not_parse_only_has_comment_lines(tmp_path: Path) -> None:
    (tmp_path / "broken.py").write_text('# the result is never None\ndef f(:\n    """Docs."""\n', encoding="utf-8")
    ctx = context().model_copy(update={"repo_dir": tmp_path})
    hypothesis = CHUNK.model_copy(update={"file": "broken.py", "line": 2})

    check = check_evidence(
        ctx, with_evidence(cite("comment", 1, "broken.py"), cite("docstring", 3, "broken.py"), hypothesis=hypothesis)
    )

    assert check is not None and check.dropped == 1
    assert [item.line for item in check.kept] == [1]


@pytest.mark.parametrize(
    "evidence",
    [
        {"kind": "docstring", "explanation": "no file"},
        {"kind": "language_rule", "explanation": "no rule"},
    ],
)
def test_evidence_model_requires_its_reference(evidence: dict) -> None:
    with pytest.raises(ValueError):
        Evidence.model_validate(evidence)


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra rights on Windows")
def test_symlinked_evidence_outside_the_repo_is_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "link.md").symlink_to(SEEDED.parent.parent / "test_checks.py")
    ctx = context().model_copy(update={"repo_dir": repo})

    assert check_evidence(ctx, with_evidence(cite("readme", 1, "link.md"))) is None
