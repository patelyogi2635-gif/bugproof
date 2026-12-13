import shutil
from functools import cache
from pathlib import Path

import pytest

from app.agent.model import BugHypothesis, FixResult, FixStatus, HypothesisRecord
from app.core.config import Settings
from app.core.errors import AppError
from app.repomap.controller import build_repo_map
from app.repomap.model import RepoMap
from app.runs.model import FindingStatus
from app.sandbox.model import TestCaseResult, TestOutcome
from evals.controller import (
    build_findings,
    build_report,
    content_sha,
    git_sha,
    holdout_outcomes,
    is_done,
    load_benchmark,
    load_runs,
    match_bug,
    parse_labels,
    pooled,
    render_markdown,
    repo_metrics,
    resolve_function,
    save_run,
    spread,
)
from evals.model import EvalFinding, EvalMetadata, Label, RepoRun, RepStatus
from tests.agent.fakes import hypothesis_with

BENCHMARK = Path(__file__).resolve().parents[2] / "evals" / "repos"
METADATA = EvalMetadata(
    bugproof_version="0.10.0",
    git_sha="a" * 40,
    date="2026-12-13T00:00:00+00:00",
    repetitions=2,
    configured_models=["groq:m"],
    used_models=["groq:m"],
)


@cache
def benchmark() -> dict:
    return {repo.name: repo for repo in load_benchmark(BENCHMARK)}


@cache
def money_map() -> RepoMap:
    return build_repo_map(benchmark()["money"].repo_dir, Settings(_env_file=None))


def finding(seq: int, status: FindingStatus, matched: str | None, **fields) -> EvalFinding:
    values = {
        "seq": seq,
        "file": "money/percent.py",
        "line": 30,
        "function": "discount_percent",
        "stated_function": "discount_percent",
        "claim": "wrong discount",
        "status": status,
        "matched_bug": matched,
        **fields,
    }
    return EvalFinding(**values)


def money_run(repetition: int = 1, **fields) -> RepoRun:
    values = {
        "repo": "money",
        "repetition": repetition,
        "run_id": "r",
        "status": RepStatus.DONE,
        "seeded": 2,
        "findings": [
            finding(1, FindingStatus.FIXED, "money-discount"),
            finding(2, FindingStatus.CONFIRMED, "money-discount"),
            finding(3, FindingStatus.CONFIRMED, None, file="money/rounding.py", function="round_to_step_x"),
            finding(4, FindingStatus.REJECTED, "money-round", file="money/rounding.py", function="round_to_step"),
            finding(5, FindingStatus.UNVERIFIED, None, function="percent_of"),
        ],
        "holdout": {"money-discount": True},
        "llm_calls": 7,
        "tokens": 9000,
        "wall_s": 120.4,
        **fields,
    }
    return RepoRun(**values)


def clean_run(repetition: int = 1, confirmed: int = 0) -> RepoRun:
    findings = [
        finding(index + 1, FindingStatus.CONFIRMED, None, file="cleanstats/stats.py", function="median")
        for index in range(confirmed)
    ]
    return RepoRun(repo="clean", repetition=repetition, run_id="c", status=RepStatus.DONE, seeded=0, findings=findings)


def test_benchmark_loads_every_repo_with_its_truth() -> None:
    repos = benchmark()

    assert sorted(repos) == ["clean", "intervals", "money", "settings_merge", "slugger", "textwin"]
    assert sum(len(repo.truth.bugs) for repo in repos.values()) == 8
    assert repos["clean"].truth.bugs == []
    origins = {bug.origin.value for repo in repos.values() for bug in repo.truth.bugs}
    assert origins == {"hand", "mutation"}
    for repo in repos.values():
        for bug in repo.truth.bugs:
            assert (repo.holdout_dir / bug.holdout).is_file()
            assert not (repo.repo_dir / bug.holdout).exists()


def test_unknown_repo_name_is_refused() -> None:
    with pytest.raises(AppError) as caught:
        load_benchmark(BENCHMARK, ["nope"])

    assert caught.value.details["repos"] == ["nope"]


def test_content_sha_is_stable_and_follows_content(tmp_path: Path) -> None:
    source = benchmark()["intervals"].repo_dir
    copy = tmp_path / "copy"
    shutil.copytree(source, copy)

    first = content_sha(source)
    assert first == content_sha(copy) and len(first) == 40
    (copy / "README.md").write_text("changed\n", encoding="utf-8")
    assert content_sha(copy) != first


@pytest.mark.parametrize(
    ("line", "stated", "expected"),
    [
        (29, "wrong_name", "discount_percent"),
        (14, "x", "percent_of"),
        (16, "between_functions", "between_functions"),
    ],
)
def test_function_comes_from_the_line_not_the_stated_name(line: int, stated: str, expected: str) -> None:
    assert resolve_function(money_map(), "money/percent.py", line, stated) == expected


def test_unknown_file_keeps_the_stated_name() -> None:
    assert resolve_function(money_map(), "money/missing.py", 3, "f") == "f"


@pytest.mark.parametrize(
    ("file", "function", "expected"),
    [
        ("money/percent.py", "discount_percent", "money-discount"),
        ("./money\\percent.py", "Pricing.discount_percent", "money-discount"),
        ("money/percent.py", "percent_of", None),
        ("money/rounding.py", "discount_percent", None),
    ],
)
def test_matching_rule_is_same_file_and_function(file: str, function: str, expected: str | None) -> None:
    assert match_bug(file, function, benchmark()["money"].truth.bugs) == expected


def test_findings_are_built_from_stored_hypotheses() -> None:
    hypothesis = BugHypothesis.model_validate(
        hypothesis_with(file="money/percent.py", line=29, function="percent_of", claim="swapped")
    )
    fix = FixResult(seq=1, status=FixStatus.FIXED, warnings=["special case"])
    records = [
        HypothesisRecord(
            hypothesis=hypothesis, fingerprint="f1", seq=1, status=FindingStatus.FIXED, repro_test="code", fix=fix
        ),
        HypothesisRecord(hypothesis=hypothesis.model_copy(update={"line": 14}), fingerprint="f2", seq=2),
    ]

    built = build_findings(records, money_map(), benchmark()["money"].truth.bugs)

    assert [(item.function, item.matched_bug, item.fix_warnings) for item in built] == [
        ("discount_percent", "money-discount", 1),
        ("percent_of", None, 0),
    ]
    assert built[0].repro_test == "code" and built[0].stated_function == "percent_of"


def case(nodeid: str, outcome: TestOutcome) -> TestCaseResult:
    return TestCaseResult(nodeid=nodeid, outcome=outcome)


def test_holdout_outcomes_per_fixed_bug_and_regressions() -> None:
    tests = [
        case("bugproof_holdout.test_holdout_money_discount::test_holdout_other_prices", TestOutcome.PASSED),
        case("bugproof_holdout.test_holdout_money_round::test_holdout_other_halfway_values", TestOutcome.FAILED),
        case("tests.test_money::test_percent_of", TestOutcome.PASSED),
        case("tests.test_money::test_round_up", TestOutcome.FAILED),
        case("tests.test_money::test_exact_multiple", TestOutcome.ERROR),
    ]

    holdout, regressions = holdout_outcomes(tests, benchmark()["money"].truth.bugs, {"money-discount", "money-round"})

    assert holdout == {"money-discount": True, "money-round": False}
    assert regressions == ["tests.test_money::test_exact_multiple", "tests.test_money::test_round_up"]


def test_a_missing_or_uncollected_holdout_test_fails() -> None:
    tests = [case("bugproof_holdout.test_holdout_money_round", TestOutcome.ERROR)]

    holdout, _ = holdout_outcomes(tests, benchmark()["money"].truth.bugs, {"money-discount", "money-round"})

    assert holdout == {"money-discount": False, "money-round": False}


def test_repo_metrics() -> None:
    row = repo_metrics(money_run(), {})

    assert (row.hypotheses, row.rejected, row.confirmed, row.confirmed_matching) == (5, 1, 3, 2)
    assert (row.found, row.unmatched_confirmed, row.fixed, row.false_confirms) == (1, 1, 1, 0)
    assert (row.recall, row.precision, row.precision_labeled) == (0.5, 0.6667, 0.6667)
    assert (row.llm_precision, row.fix_rate) == (0.6, 0.3333)
    assert (row.holdout_passed, row.holdout_total, row.regressions) == (1, 1, 0)
    assert (row.llm_calls, row.tokens, row.wall_s) == (7, 9000, 120.4)


def test_labels_change_only_the_labeled_precision() -> None:
    labels = {
        "money:money/rounding.py:round_to_step_x": Label.REAL_UNSEEDED_BUG,
        "money:other.py:f": Label.FALSE_CONFIRM,
    }

    row = repo_metrics(money_run(), labels)

    assert (row.precision, row.precision_labeled, row.labeled_correct) == (0.6667, 1.0, 3)


def test_clean_repo_counts_false_confirms_and_has_no_recall() -> None:
    row = repo_metrics(clean_run(confirmed=2), {})

    assert (row.false_confirms, row.recall, row.precision) == (2, None, 0.0)


def test_empty_run_has_undefined_ratios() -> None:
    row = repo_metrics(money_run(findings=[], holdout={}, status=RepStatus.TIMEOUT), {})

    assert (row.recall, row.precision, row.llm_precision, row.fix_rate) == (0.0, None, None, None)
    assert row.status == RepStatus.TIMEOUT


def test_pooled_row_sums_counts_and_recomputes_ratios() -> None:
    rows = [repo_metrics(money_run(), {}), repo_metrics(clean_run(confirmed=1), {})]

    total = pooled(rows, 1)

    assert (total.repo, total.seeded, total.confirmed, total.false_confirms) == ("(all)", 2, 4, 1)
    assert (total.recall, total.precision, total.status) == (0.5, 0.5, RepStatus.DONE)
    failed = pooled([*rows, repo_metrics(money_run(status=RepStatus.FAILED), {})], 1)
    assert failed.status == RepStatus.FAILED


def test_spread_ignores_undefined_values() -> None:
    assert spread([0.5, None, 1.0]).model_dump() == {"mean": 0.75, "min": 0.5, "max": 1.0}
    assert spread([None]).model_dump() == {"mean": None, "min": None, "max": None}


def test_report_pools_each_repetition_and_lists_unmatched_findings() -> None:
    runs = [money_run(1), clean_run(1), money_run(2, findings=[]), clean_run(2, confirmed=1)]
    labels = {"clean:cleanstats/stats.py:median": Label.FALSE_CONFIRM}

    report = build_report(runs, labels, METADATA)

    assert [(row.repo, row.repetition) for row in report.repos] == [
        ("clean", 1),
        ("money", 1),
        ("clean", 2),
        ("money", 2),
    ]
    assert [row.recall for row in report.totals] == [0.5, 0.0]
    assert report.spread["recall"].model_dump() == {"mean": 0.25, "min": 0.0, "max": 0.5}
    assert report.spread["false_confirms"].model_dump() == {"mean": 0.5, "min": 0.0, "max": 1.0}
    assert [(item.key, item.repetition, item.label) for item in report.unmatched] == [
        ("money:money/rounding.py:round_to_step_x", 1, None),
        ("clean:cleanstats/stats.py:median", 2, Label.FALSE_CONFIRM),
    ]
    assert report.labels_applied == 1
    assert report.metadata.git_sha == "a" * 40


def test_markdown_has_the_headline_table_and_escapes_claims() -> None:
    hostile = finding(3, FindingStatus.CONFIRMED, None, claim="x | y [link](http://e) <b>@team", function="f")
    runs = [money_run(findings=[hostile]), clean_run()]

    text = render_markdown(build_report(runs, {}, METADATA))

    assert "| Recall (seeded bugs confirmed) | 0.00 | 0.00 | 0.00 |" in text
    assert "| False confirms on the clean repo | 0.00 | 0.00 | 0.00 |" in text
    assert "hunter proposed 1 hypotheses; the verifier confirmed 1" in text
    assert "x \\| y \\[link\\](http://e) &lt;b&gt;@​team" in text
    assert "<b>" not in text
    assert "`money:money/percent.py:f`" in text and "unlabeled" in text


def test_markdown_without_unmatched_findings() -> None:
    text = render_markdown(build_report([clean_run()], {}, METADATA))

    assert "None: every confirmed finding matched a seeded bug." in text
    assert "| (all) | 1 | done |" in text


@pytest.mark.parametrize(
    "text",
    ['{"a:b:c": "maybe"}', "[]", "not json", '{"a:b:c": 1}'],
)
def test_malformed_labels_are_a_clear_error(text: str) -> None:
    with pytest.raises(AppError) as caught:
        parse_labels(text)

    assert "labels.json must map" in caught.value.message


def test_labels_parse() -> None:
    assert parse_labels('{"a:b:c": "real_unseeded_bug"}') == {"a:b:c": Label.REAL_UNSEEDED_BUG}


def test_saved_runs_resume_only_when_done(tmp_path: Path) -> None:
    repos = [benchmark()["money"], benchmark()["clean"]]
    saved = save_run(
        tmp_path, money_run(findings=[finding(1, FindingStatus.CONFIRMED, None, repro_test="def test_x(): ...")])
    )
    save_run(tmp_path, clean_run().model_copy(update={"status": RepStatus.TIMEOUT}))

    assert is_done(tmp_path, "money", 1) and not is_done(tmp_path, "clean", 1) and not is_done(tmp_path, "money", 2)
    assert saved.findings[0].repro_path == "evals/results/repro/money-1-1.py.txt"
    assert (tmp_path / "repro" / "money-1-1.py.txt").read_text(encoding="utf-8") == "def test_x(): ..."
    loaded = load_runs(tmp_path, repos, 1)
    assert [(run.repo, run.status) for run in loaded] == [("money", RepStatus.DONE), ("clean", RepStatus.TIMEOUT)]
    assert "repro_test" not in (tmp_path / "runs" / "money-1.json").read_text(encoding="utf-8")
    assert load_runs(tmp_path, repos, 0) == []


def test_git_sha_outside_a_checkout_is_unknown(tmp_path: Path) -> None:
    assert git_sha(tmp_path) == "unknown"
