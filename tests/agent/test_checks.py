import os
from functools import cache
from pathlib import Path

import pytest

from app.agent.controller import check_evidence, module_names, static_problems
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


def test_evidence_keeps_the_repositorys_own_text() -> None:
    cited = check_evidence(context(), CHUNK.evidence)

    assert cited is not None and cited[0].cited_text is not None
    assert cited[0].cited_text.startswith("The last list holds the remaining items")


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
    assert check_evidence(context(), [Evidence.model_validate(evidence)]) is None


def test_one_bad_citation_rejects_all_evidence() -> None:
    good = CHUNK.evidence[0]
    bad = Evidence(kind="docstring", file="seeded/chunks.py", line=3, explanation="blank")

    assert check_evidence(context(), [good, bad]) is None


def test_language_rule_needs_no_file() -> None:
    rule = Evidence(kind="language_rule", rule="range end is exclusive", explanation="range(0, n) stops at n - 1")

    cited = check_evidence(context(), [rule])

    assert cited is not None and cited[0].cited_text is None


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

    assert check_evidence(ctx, [Evidence(kind="readme", file="link.md", line=1, explanation="x")]) is None
