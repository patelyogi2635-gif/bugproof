import asyncio
import hashlib
import logging
import shutil
import subprocess
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path, PurePosixPath
from statistics import fmean
from uuid import UUID, uuid4

from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agent.fixes import rebuild_applied
from app.agent.model import HypothesisRecord
from app.agent.repository import load_agent_progress
from app.core.config import Settings
from app.core.db import transaction
from app.core.errors import AppError, ErrorCode
from app.llm.model import LLMRuntime
from app.repomap.controller import build_repo_map
from app.repomap.model import RepoMap, Symbol, SymbolKind
from app.report.controller import code_span, md_text
from app.repos.controller import normalize_repo_path, remove_workspace
from app.runs.model import FindingStatus, RunRecord, RunStatus
from app.runs.repository import get_run, insert_run, transition_status
from app.sandbox.controller import run_baseline
from app.sandbox.model import BaselineStatus, SandboxInfo, TestCaseResult, TestOutcome
from app.worker.controller import Scanner, make_agent, make_sandbox, run_pipeline, run_worker, sweep_sandbox_containers
from evals.model import (
    BenchRepo,
    EvalFinding,
    EvalMetadata,
    EvalReport,
    Label,
    RepoMetrics,
    RepoRun,
    RepoTruth,
    RepStatus,
    Spread,
    TruthBug,
    UnmatchedFinding,
)
from evals.repository import count_active_runs, llm_usage

logger = logging.getLogger("evals")

EVAL_OWNER = "evals"
EVAL_REF = "eval"
HOLDOUT_DIR = "bugproof_holdout"
TIMEOUT_CODE = "eval_timeout"
INTERRUPTED_CODE = "eval_interrupted"
WORKER_STOPPED_CODE = "eval_worker_stopped"
SETTLED = frozenset({RunStatus.DONE, RunStatus.FAILED})
ACTIVE = frozenset({RunStatus.QUEUED, RunStatus.RUNNING})
GIT_TIMEOUT_S = 10.0
SPREAD_METRICS = ("recall", "precision", "precision_labeled", "llm_precision", "false_confirms", "fix_rate")
LABELS = TypeAdapter(dict[str, Label])

RunHoldout = Callable[[Path, Path, UUID], Awaitable[list[TestCaseResult] | str]]


def load_benchmark(root: Path, names: list[str] | None = None) -> list[BenchRepo]:
    """Load the benchmark repos: every folder under ``root`` with a ``truth.json`` (blocking).

    Args:
        root: ``evals/repos``.
        names: Only these repos; None for all.

    Returns:
        The repos, sorted by name.

    Raises:
        AppError: VALIDATION_ERROR for an unknown name or an invalid ``truth.json``.
    """
    found: dict[str, BenchRepo] = {}
    for folder in sorted(path for path in root.iterdir() if (path / "truth.json").is_file()):
        try:
            truth = RepoTruth.model_validate_json((folder / "truth.json").read_text(encoding="utf-8"))
        except ValidationError as exc:
            raise AppError(ErrorCode.VALIDATION_ERROR, "Invalid truth.json", {"repo": folder.name}) from exc
        found[folder.name] = BenchRepo(name=folder.name, root=folder, truth=truth)
    unknown = sorted(set(names or []) - found.keys())
    if unknown:
        raise AppError(ErrorCode.VALIDATION_ERROR, "Unknown benchmark repo", {"repos": unknown, "known": sorted(found)})
    return [repo for name, repo in found.items() if names is None or name in names]


def content_sha(repo_dir: Path) -> str:
    """Hash a benchmark repo's files into a stable 40-hex pseudo commit SHA (blocking).

    The map cache is keyed by commit SHA, so a changed fixture gets a new key.

    Args:
        repo_dir: Folder to hash.

    Returns:
        SHA-1 hex of every relative path and its bytes, in sorted order.
    """
    digest = hashlib.sha1(usedforsecurity=False)
    for path in sorted(item for item in repo_dir.rglob("*") if item.is_file() and "__pycache__" not in item.parts):
        digest.update(path.relative_to(repo_dir).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def normal_path(path: str) -> str:
    """Normalize a repository path from the model with the agent's shared rule.

    Args:
        path: Path.

    Returns:
        The normalized POSIX path, or the text unchanged when the rule refuses it (it then matches nothing).
    """
    return normalize_repo_path(path) or path


def symbol_at(symbols: list[Symbol], line: int, prefix: str = "") -> str | None:
    """Find the innermost function or method whose lines hold ``line``.

    Args:
        symbols: Outline symbols.
        line: Line number.
        prefix: Qualified name of the enclosing class.

    Returns:
        The qualified name (``Class.method``), or None when no function holds the line.
    """
    for symbol in symbols:
        if not symbol.line <= line <= symbol.end_line:
            continue
        name = f"{prefix}{symbol.name}"
        inner = symbol_at(symbol.children, line, f"{name}.")
        if inner is not None:
            return inner
        if symbol.kind != SymbolKind.CLASS:
            return name
    return None


def resolve_function(repo_map: RepoMap, file: str, line: int, stated: str) -> str:
    """Work out which function a finding is in from its line, not from the name the model gave.

    Args:
        repo_map: Map of the benchmark repo.
        file: Finding file.
        line: Finding line.
        stated: Function name the hunter gave, used when the line is outside every function.

    Returns:
        Qualified function name.
    """
    path = normal_path(file)
    for outline in repo_map.files:
        if outline.path == path:
            return symbol_at(outline.symbols, line) or stated
    return stated


def short_name(function: str) -> str:
    """Last part of a qualified name: ``Class.method`` gives ``method``.

    Args:
        function: Function name.

    Returns:
        The bare name.
    """
    return function.rsplit(".", 1)[-1]


def match_bug(file: str, function: str, bugs: list[TruthBug]) -> str | None:
    """Apply the matching rule: same file and same function (bare names compared).

    Args:
        file: Finding file.
        function: Resolved function of the finding.
        bugs: Seeded bugs of the repo.

    Returns:
        The matched bug ID, or None.
    """
    for bug in bugs:
        if normal_path(bug.file) == normal_path(file) and short_name(bug.function) == short_name(function):
            return bug.id
    return None


def build_findings(records: list[HypothesisRecord], repo_map: RepoMap, bugs: list[TruthBug]) -> list[EvalFinding]:
    """Turn the stored hypotheses of a run into scored findings.

    Args:
        records: Stored agent hypotheses with their verdicts and fixes.
        repo_map: Map of the benchmark repo.
        bugs: Seeded bugs.

    Returns:
        One finding per stored hypothesis, in ``seq`` order.
    """
    findings: list[EvalFinding] = []
    for record in records:
        hypothesis = record.hypothesis
        function = resolve_function(repo_map, hypothesis.file, hypothesis.line, hypothesis.function)
        findings.append(
            EvalFinding(
                seq=record.seq or 0,
                file=normal_path(hypothesis.file),
                line=hypothesis.line,
                function=function,
                stated_function=hypothesis.function,
                claim=hypothesis.claim,
                status=record.status,
                fix_warnings=len(record.fix.warnings) if record.fix else 0,
                matched_bug=match_bug(hypothesis.file, function, bugs),
                repro_test=record.repro_test,
            )
        )
    return findings


def holdout_outcomes(
    tests: list[TestCaseResult], bugs: list[TruthBug], bug_ids: set[str]
) -> tuple[dict[str, bool], list[str]]:
    """Read the holdout run: which fixed bugs pass their hidden test, and which own tests now fail.

    JUnit test IDs are ``<dotted module>::<name>``, so a holdout case contains ``bugproof_holdout.<stem>``.

    Args:
        tests: Test cases of the run with the fixes and the holdout tests.
        bugs: Seeded bugs.
        bug_ids: Bugs that a matching finding fixed.

    Returns:
        Holdout passed per fixed bug (False when its test is missing or did not pass), and the IDs of the repo's own
        tests that failed or errored (regressions).
    """
    holdout: dict[str, bool] = {}
    for bug in bugs:
        if bug.id not in bug_ids:
            continue
        marker = f"{HOLDOUT_DIR}.{PurePosixPath(bug.holdout).stem}"
        cases = [case for case in tests if marker in case.nodeid]
        holdout[bug.id] = bool(cases) and all(case.outcome == TestOutcome.PASSED for case in cases)
    regressions = sorted(
        case.nodeid
        for case in tests
        if HOLDOUT_DIR not in case.nodeid and case.outcome in (TestOutcome.FAILED, TestOutcome.ERROR)
    )
    return holdout, regressions


def ratio(part: int, whole: int) -> float | None:
    """Divide, with None for an empty denominator.

    Args:
        part: Numerator.
        whole: Denominator.

    Returns:
        The ratio rounded to 4 places, or None when ``whole`` is 0.
    """
    return round(part / whole, 4) if whole else None


def finding_key(repo: str, finding: EvalFinding) -> str:
    """Key of a finding in ``labels.json``.

    Args:
        repo: Benchmark repo name.
        finding: The finding.

    Returns:
        ``repo:file:function``.
    """
    return f"{repo}:{finding.file}:{finding.function}"


def repo_metrics(run: RepoRun, labels: dict[str, Label]) -> RepoMetrics:
    """Score one repetition of one repo.

    Args:
        run: The stored repetition.
        labels: Manual labels for unmatched confirmed findings.

    Returns:
        Its metrics.
    """
    confirmed = [finding for finding in run.findings if finding.is_confirmed]
    matching = [finding for finding in confirmed if finding.matched_bug]
    unmatched = [finding for finding in confirmed if not finding.matched_bug]
    labeled_real = sum(labels.get(finding_key(run.repo, finding)) == Label.REAL_UNSEEDED_BUG for finding in unmatched)
    fixed = [finding for finding in confirmed if finding.status == FindingStatus.FIXED]
    return RepoMetrics(
        repo=run.repo,
        repetition=run.repetition,
        status=run.status,
        seeded=run.seeded,
        found=len({finding.matched_bug for finding in matching}),
        hypotheses=len(run.findings),
        hypotheses_matching=sum(finding.matched_bug is not None for finding in run.findings),
        rejected=sum(finding.status == FindingStatus.REJECTED for finding in run.findings),
        confirmed=len(confirmed),
        confirmed_matching=len(matching),
        unmatched_confirmed=len(unmatched),
        false_confirms=len(confirmed) if run.seeded == 0 else 0,
        labeled_correct=len(matching) + labeled_real,
        fixed=len(fixed),
        holdout_passed=sum(run.holdout.values()),
        holdout_total=len(run.holdout),
        regressions=len(run.regressions),
        llm_calls=run.llm_calls,
        tokens=run.tokens,
        wall_s=round(run.wall_s, 1),
        recall=ratio(len({finding.matched_bug for finding in matching}), run.seeded),
        precision=ratio(len(matching), len(confirmed)),
        precision_labeled=ratio(len(matching) + labeled_real, len(confirmed)),
        llm_precision=ratio(sum(finding.matched_bug is not None for finding in run.findings), len(run.findings)),
        fix_rate=ratio(len(fixed), len(confirmed)),
    )


def pooled(rows: list[RepoMetrics], repetition: int) -> RepoMetrics:
    """Pool the rows of one repetition into an ``(all)`` row: counts are summed, ratios recomputed from the sums.

    Args:
        rows: Per-repo rows of that repetition.
        repetition: Repetition number.

    Returns:
        The pooled row; its status is ``done`` only when every repo finished.
    """
    total = {
        field: sum(getattr(row, field) for row in rows)
        for field in (
            "seeded",
            "found",
            "hypotheses",
            "hypotheses_matching",
            "rejected",
            "confirmed",
            "confirmed_matching",
            "unmatched_confirmed",
            "false_confirms",
            "labeled_correct",
            "fixed",
            "holdout_passed",
            "holdout_total",
            "regressions",
            "llm_calls",
            "tokens",
        )
    }
    return RepoMetrics(
        repo="(all)",
        repetition=repetition,
        status=RepStatus.DONE if all(row.status == RepStatus.DONE for row in rows) else RepStatus.FAILED,
        wall_s=round(sum(row.wall_s for row in rows), 1),
        recall=ratio(total["found"], total["seeded"]),
        precision=ratio(total["confirmed_matching"], total["confirmed"]),
        precision_labeled=ratio(total["labeled_correct"], total["confirmed"]),
        llm_precision=ratio(total["hypotheses_matching"], total["hypotheses"]),
        fix_rate=ratio(total["fixed"], total["confirmed"]),
        **total,
    )


def spread(values: list[float | None]) -> Spread:
    """Mean and min-max of a metric over repetitions, ignoring repetitions where it is undefined.

    Args:
        values: One value per repetition.

    Returns:
        The spread; all None when no repetition defines the metric.
    """
    known = [value for value in values if value is not None]
    if not known:
        return Spread(mean=None, min=None, max=None)
    return Spread(mean=round(fmean(known), 4), min=min(known), max=max(known))


def parse_labels(text: str) -> dict[str, Label]:
    """Read ``labels.json``: finding key to ``false_confirm`` or ``real_unseeded_bug``.

    Args:
        text: File content.

    Returns:
        The labels.

    Raises:
        AppError: VALIDATION_ERROR when the file is not such a JSON object.
    """
    try:
        return LABELS.validate_json(text)
    except ValidationError as exc:
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            'labels.json must map "repo:file:function" to "false_confirm" or "real_unseeded_bug"',
            {"errors": exc.error_count()},
        ) from exc


def build_report(runs: list[RepoRun], labels: dict[str, Label], metadata: EvalMetadata) -> EvalReport:
    """Score every stored repetition and pool them (pure).

    Args:
        runs: Stored repetitions, any order.
        labels: Manual labels.
        metadata: Version, commit, date and models.

    Returns:
        The report.
    """
    ordered = sorted(runs, key=lambda run: (run.repetition, run.repo))
    rows = [repo_metrics(run, labels) for run in ordered]
    repetitions = sorted({row.repetition for row in rows})
    totals = [pooled([row for row in rows if row.repetition == rep], rep) for rep in repetitions]
    unmatched = [
        UnmatchedFinding(
            key=finding_key(run.repo, finding),
            repo=run.repo,
            repetition=run.repetition,
            seq=finding.seq,
            file=finding.file,
            function=finding.function,
            claim=finding.claim,
            repro_path=finding.repro_path,
            label=labels.get(finding_key(run.repo, finding)),
        )
        for run in ordered
        for finding in run.findings
        if finding.is_confirmed and not finding.matched_bug
    ]
    return EvalReport(
        metadata=metadata,
        repos=rows,
        totals=totals,
        spread={name: spread([getattr(row, name) for row in totals]) for name in SPREAD_METRICS},
        unmatched=unmatched,
        labels_applied=sum(item.label is not None for item in unmatched),
    )


def number(value: float | None) -> str:
    """Format a metric for the table.

    Args:
        value: The value.

    Returns:
        Two decimals, or ``n/a``.
    """
    return "n/a" if value is None else f"{value:.2f}"


def render_markdown(report: EvalReport) -> str:
    """Render the report as Markdown; repo-derived text (claims, paths) is escaped.

    Args:
        report: The report.

    Returns:
        Markdown.
    """
    meta = report.metadata
    lines = [
        "# BugProof eval results",
        "",
        f"BugProof {md_text(meta.bugproof_version)}, commit {code_span(meta.git_sha[:12])}, {md_text(meta.date)}, "
        f"{meta.repetitions} repetition(s). Models that answered: "
        f"{', '.join(code_span(model) for model in meta.used_models) or 'none'}.",
        "",
        "## Headline (pooled per repetition: mean, min-max)",
        "",
        "| Metric | Mean | Min | Max |",
        "|---|---|---|---|",
    ]
    names = {
        "recall": "Recall (seeded bugs confirmed)",
        "precision": "Precision, test-verified (raw)",
        "precision_labeled": "Precision, test-verified (with labels)",
        "llm_precision": "Precision, LLM-only (all hypotheses)",
        "false_confirms": "False confirms on the clean repo",
        "fix_rate": "Fix rate (confirmed bugs with an accepted fix)",
    }
    for key, title in names.items():
        item = report.spread[key]
        lines.append(f"| {title} | {number(item.mean)} | {number(item.min)} | {number(item.max)} |")
    proposed = sum(row.hypotheses for row in report.totals)
    confirmed = sum(row.confirmed for row in report.totals)
    rejected = sum(row.rejected for row in report.totals)
    lines += [
        "",
        f"Over all repetitions the hunter proposed {proposed} hypotheses; the verifier confirmed {confirmed} with a "
        f"failing test and rejected {rejected}. The other {proposed - confirmed - rejected} were never verified "
        "(not selected or out of budget). Only confirmed findings are ever reported as bugs.",
        "",
        "## Per repo",
        "",
        "| Repo | Rep | Status | Seeded | Found | Hypotheses | Rejected | Confirmed | Matching | Fixed | Holdout passed "
        "| Regressions | LLM calls | Tokens | Time (s) |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in [*report.repos, *report.totals]:
        holdout = f"{row.holdout_passed}/{row.holdout_total}" if row.holdout_total else "-"
        lines.append(
            f"| {md_text(row.repo)} | {row.repetition} | {row.status.value} | {row.seeded} | {row.found} | "
            f"{row.hypotheses} | {row.rejected} | {row.confirmed} | {row.confirmed_matching} | {row.fixed} | "
            f"{holdout} | {row.regressions} | {row.llm_calls} | {row.tokens} | {row.wall_s:.0f} |"
        )
    lines += ["", "## Unmatched confirmed findings (manual review)", ""]
    if not report.unmatched:
        lines.append("None: every confirmed finding matched a seeded bug.")
    else:
        lines += [
            "Label each one in `evals/results/labels.json` as `false_confirm` or `real_unseeded_bug`, keyed by the "
            f"Key column ({report.labels_applied} of {len(report.unmatched)} labeled).",
            "",
            "| Key | Rep | Seq | Claim | Repro test | Label |",
            "|---|---|---|---|---|---|",
        ]
        for item in report.unmatched:
            repro = code_span(item.repro_path) if item.repro_path else "-"
            label = item.label.value if item.label else "unlabeled"
            lines.append(
                f"| {code_span(item.key)} | {item.repetition} | {item.seq} | {md_text(item.claim, 200)} | {repro} "
                f"| {label} |"
            )
    return "\n".join(lines) + "\n"


def run_file(results_dir: Path, repo: str, repetition: int) -> Path:
    """Path of one repetition's stored result.

    Args:
        results_dir: ``evals/results``.
        repo: Repo name.
        repetition: Repetition number.

    Returns:
        ``runs/<repo>-<repetition>.json``.
    """
    return results_dir / "runs" / f"{repo}-{repetition}.json"


def load_runs(results_dir: Path, repos: list[BenchRepo], repetitions: int) -> list[RepoRun]:
    """Load every stored repetition of the given repos up to ``repetitions`` (blocking).

    Args:
        results_dir: ``evals/results``.
        repos: Benchmark repos.
        repetitions: Highest repetition.

    Returns:
        The stored runs.
    """
    stored: list[RepoRun] = []
    for repo in repos:
        for repetition in range(1, repetitions + 1):
            path = run_file(results_dir, repo.name, repetition)
            if path.is_file():
                stored.append(RepoRun.model_validate_json(path.read_text(encoding="utf-8")))
    return stored


def is_done(results_dir: Path, repo: str, repetition: int) -> bool:
    """Tell whether a repetition already finished as ``done`` (resume skips it; failed and timed-out ones rerun).

    Args:
        results_dir: ``evals/results``.
        repo: Repo name.
        repetition: Repetition number.

    Returns:
        True when its stored result has status ``done``.
    """
    path = run_file(results_dir, repo, repetition)
    if not path.is_file():
        return False
    return RepoRun.model_validate_json(path.read_text(encoding="utf-8")).status == RepStatus.DONE


def save_run(results_dir: Path, run: RepoRun) -> RepoRun:
    """Store a repetition and the repro tests of its confirmed findings, for manual review (blocking).

    Repro tests are model-written code: they are saved as text for review and never run here.

    Args:
        results_dir: ``evals/results``.
        run: The repetition.

    Returns:
        The run with ``repro_path`` set on its confirmed findings.
    """
    repro_dir = results_dir / "repro"
    repro_dir.mkdir(parents=True, exist_ok=True)
    findings: list[EvalFinding] = []
    for finding in run.findings:
        if finding.is_confirmed and finding.repro_test:
            name = f"{run.repo}-{run.repetition}-{finding.seq}.py.txt"
            (repro_dir / name).write_text(finding.repro_test, encoding="utf-8")
            finding = finding.model_copy(update={"repro_path": f"evals/results/repro/{name}"})
        findings.append(finding)
    saved = run.model_copy(update={"findings": findings})
    path = run_file(results_dir, run.repo, run.repetition)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(saved.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return saved


def write_report(results_dir: Path, report: EvalReport) -> None:
    """Write ``results.json`` and ``results.md`` (blocking).

    Args:
        results_dir: ``evals/results``.
        report: The report.
    """
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / "results.json").write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    (results_dir / "results.md").write_text(render_markdown(report), encoding="utf-8")


def git_sha(repo_root: Path) -> str:
    """Read the checked-out commit with a read-only ``git rev-parse HEAD`` (blocking).

    Args:
        repo_root: BugProof checkout.

    Returns:
        The SHA, or ``unknown`` when git is missing or this is not a checkout.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = result.stdout.strip()
    return sha if result.returncode == 0 and len(sha) == 40 else "unknown"


def build_metadata(
    settings: Settings, runtime: LLMRuntime, runs: list[RepoRun], sha: str, repetitions: int
) -> EvalMetadata:
    """Collect what produced the numbers.

    Args:
        settings: Settings.
        runtime: LLM runtime (its configured provider chain).
        runs: Stored repetitions (the models that answered).
        sha: BugProof commit.
        repetitions: Requested repetitions.

    Returns:
        The metadata.
    """
    configured = [f"{state.config.name.value}:{state.config.model}" for state in runtime.providers]
    return EvalMetadata(
        bugproof_version=settings.app_version,
        git_sha=sha,
        date=datetime.now(UTC).isoformat(timespec="seconds"),
        repetitions=repetitions,
        configured_models=configured,
        used_models=sorted({model for run in runs for model in run.models}),
    )


async def copy_repo(source: Path, run: RunRecord, workspace: Path, settings: Settings) -> None:
    """Clone step for evals: copy the benchmark repo instead of cloning from GitHub.

    Args:
        source: The benchmark's ``repo`` folder.
        run: Claimed run.
        workspace: Fresh attempt folder.
        settings: Settings.
    """
    await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=False)
    await asyncio.to_thread(shutil.copytree, source, workspace, dirs_exist_ok=True)


def make_holdout_runner(info: SandboxInfo, settings: Settings) -> RunHoldout:
    """Build the sandbox run for the holdout check.

    Args:
        info: Checked sandbox.
        settings: Settings.

    Returns:
        A function that runs a prepared folder's tests in a fresh container and gives the test cases, or the
        baseline status when the run did not produce results.
    """

    async def run(repo_dir: Path, work_dir: Path, run_id: UUID) -> list[TestCaseResult] | str:
        report = await run_baseline(repo_dir, work_dir, run_id, uuid4().hex, info, settings)
        if report.status not in (BaselineStatus.PASSED, BaselineStatus.FAILED):
            return report.status.value
        return report.tests

    return run


def prepare_holdout(
    bench: BenchRepo, records: list[HypothesisRecord], repo_map: RepoMap, target: Path, settings: Settings
) -> None:
    """Copy the repo, apply every accepted fix in the order the fixer applied them, and add all holdout tests
    (blocking).

    Args:
        bench: Benchmark repo.
        records: Stored hypotheses.
        repo_map: Map of the repo.
        target: New folder.
        settings: Settings.

    Raises:
        AppError: INTERNAL_ERROR when a stored fix no longer applies.
    """
    shutil.copytree(bench.repo_dir, target)
    fixed = sorted(
        (record for record in records if record.fix is not None and record.status == FindingStatus.FIXED),
        key=lambda record: (record.rank is None, record.rank or 0, record.seq or 0),
    )
    for path, text in rebuild_applied(
        target, repo_map, [record.fix for record in fixed if record.fix], settings
    ).items():
        (target / path).write_text(text, encoding="utf-8", newline="\n")
    holdout = target / HOLDOUT_DIR
    holdout.mkdir()
    for bug in bench.truth.bugs:
        shutil.copyfile(bench.holdout_dir / bug.holdout, holdout / bug.holdout)


async def check_holdout(
    bench: BenchRepo,
    records: list[HypothesisRecord],
    findings: list[EvalFinding],
    repo_map: RepoMap,
    run_id: UUID,
    settings: Settings,
    run_holdout: RunHoldout,
) -> tuple[dict[str, bool], list[str], str | None]:
    """Run the hidden holdout tests and the repo's own tests against the accepted fixes.

    Args:
        bench: Benchmark repo.
        records: Stored hypotheses.
        findings: Scored findings (which bugs a fix claims).
        repo_map: Map of the repo.
        run_id: Eval run (container labels).
        settings: Settings.
        run_holdout: Sandbox runner.

    Returns:
        Holdout result per fixed bug, own-test regressions, and a problem when the check could not run.
    """
    bug_ids = {
        finding.matched_bug for finding in findings if finding.matched_bug and finding.status == FindingStatus.FIXED
    }
    if not any(finding.status == FindingStatus.FIXED for finding in findings):
        return {}, [], None
    work = settings.workspace_root / "evals" / f"{run_id}-holdout"
    try:
        await asyncio.to_thread(work.mkdir, parents=True, exist_ok=False)
        try:
            await asyncio.to_thread(prepare_holdout, bench, records, repo_map, work / "repo", settings)
        except AppError:
            return dict.fromkeys(sorted(bug_ids), False), [], "fixes_do_not_apply"
        tests = await run_holdout(work / "repo", work, run_id)
        if isinstance(tests, str):
            return dict.fromkeys(sorted(bug_ids), False), [], tests
        holdout, regressions = holdout_outcomes(tests, bench.truth.bugs, bug_ids)
        return holdout, regressions, None
    finally:
        await remove_workspace(work)


async def ensure_queue_is_free(engine: AsyncEngine, settings: Settings) -> None:
    """Refuse to start while other runs are queued or running: the eval worker would claim them with its local
    clone step.

    Args:
        engine: Engine.
        settings: Settings.

    Raises:
        AppError: SERVER_BUSY when the queue is not empty.
    """
    async with transaction(engine, settings) as conn:
        active = await count_active_runs(conn)
    if active:
        raise AppError(
            ErrorCode.SERVER_BUSY,
            "Other runs are queued or running; stop other workers and let them finish before an eval",
            {"active_runs": active},
        )


async def wait_for_run(
    engine: AsyncEngine, settings: Settings, run_id: UUID, worker: asyncio.Task, stop: asyncio.Event
) -> str | None:
    """Poll a run until it settles, the per-repo deadline passes, the worker dies or a stop is requested.

    Args:
        engine: Engine.
        settings: Settings.
        run_id: Run ID.
        worker: The eval worker task.
        stop: Set on Ctrl+C.

    Returns:
        None when the run settled, else the error code to fail it with.

    Raises:
        AppError: RUN_NOT_FOUND when the run disappeared.
    """
    deadline = time.monotonic() + settings.eval_repo_timeout_s
    while True:
        async with transaction(engine, settings) as conn:
            record = await get_run(conn, run_id)
        if record is None:
            raise AppError(ErrorCode.RUN_NOT_FOUND, "Eval run disappeared", {"run_id": str(run_id)})
        if record.status in SETTLED:
            return None
        if stop.is_set():
            return INTERRUPTED_CODE
        if worker.done():
            return WORKER_STOPPED_CODE
        if time.monotonic() >= deadline:
            return TIMEOUT_CODE
        await asyncio.sleep(settings.eval_poll_interval_s)


async def run_repetition(
    engine: AsyncEngine,
    settings: Settings,
    bench: BenchRepo,
    repetition: int,
    *,
    info: SandboxInfo,
    runtime: LLMRuntime,
    scanner: Scanner,
    stop: asyncio.Event,
    run_holdout: RunHoldout | None = None,
) -> RepoRun | None:
    """Run the real pipeline once on a benchmark repo and score it.

    A worker with a local clone step runs only for this repetition. When it does not settle in time the run is
    marked failed, so nothing stays queued.

    Args:
        engine: Engine.
        settings: Settings (publishing off, one job).
        bench: Benchmark repo.
        repetition: Repetition number.
        info: Checked sandbox.
        runtime: LLM runtime.
        scanner: Scan step.
        stop: Set on Ctrl+C.
        run_holdout: Holdout runner; the real sandbox when None.

    Returns:
        The scored repetition, or None when it was interrupted.
    """
    sha = await asyncio.to_thread(content_sha, bench.repo_dir)
    async with transaction(engine, settings) as conn:
        run = await insert_run(
            conn, uuid4(), f"{EVAL_OWNER}/{bench.name}", f"https://github.com/{EVAL_OWNER}/{bench.name}", EVAL_REF, sha
        )
    logger.info("eval_run_started", extra={"repo": bench.name, "repetition": repetition, "run_id": str(run.id)})
    pipeline = partial(
        run_pipeline,
        sandbox=make_sandbox(info),
        scanner=scanner,
        agent=make_agent(runtime),
        clone=partial(copy_repo, bench.repo_dir),
    )
    worker_stop = asyncio.Event()
    worker = asyncio.create_task(
        run_worker(
            engine, settings, worker_stop, pipeline, f"eval-{bench.name}", container_sweeper=sweep_sandbox_containers
        )
    )
    try:
        unsettled = await wait_for_run(engine, settings, run.id, worker, stop)
    finally:
        worker_stop.set()
        await worker
    async with transaction(engine, settings) as conn:
        if unsettled is not None:
            await transition_status(conn, run.id, RunStatus.FAILED, ACTIVE, unsettled, unsettled)
        record = await get_run(conn, run.id)
    if record is None:
        raise AppError(ErrorCode.RUN_NOT_FOUND, "Eval run disappeared", {"run_id": str(run.id)})
    if unsettled == INTERRUPTED_CODE:
        logger.warning("eval_run_interrupted", extra={"repo": bench.name, "repetition": repetition})
        return None
    async with transaction(engine, settings) as conn:
        _, records = await load_agent_progress(conn, run.id)
        calls, tokens, models = await llm_usage(conn, run.id)
    repo_map = await asyncio.to_thread(build_repo_map, bench.repo_dir, settings)
    findings = build_findings(records, repo_map, bench.truth.bugs)
    holdout, regressions, problem = await check_holdout(
        bench, records, findings, repo_map, run.id, settings, run_holdout or make_holdout_runner(info, settings)
    )
    status = RepStatus.DONE if record.status == RunStatus.DONE else RepStatus.FAILED
    if record.error_code == TIMEOUT_CODE:
        status = RepStatus.TIMEOUT
    finished = record.finished_at or record.updated_at
    result = RepoRun(
        repo=bench.name,
        repetition=repetition,
        run_id=str(run.id),
        status=status,
        error_code=record.error_code,
        seeded=len(bench.truth.bugs),
        findings=findings,
        holdout=holdout,
        holdout_problem=problem,
        regressions=regressions,
        llm_calls=calls,
        tokens=tokens,
        models=models,
        wall_s=max(0.0, (finished - record.created_at).total_seconds()),
    )
    logger.info(
        "eval_run_finished",
        extra={
            "repo": bench.name,
            "repetition": repetition,
            "status": status.value,
            "error_code": record.error_code,
            "hypotheses": len(findings),
            "confirmed": sum(finding.is_confirmed for finding in findings),
            "llm_calls": calls,
        },
    )
    return result


async def run_eval(
    engine: AsyncEngine,
    settings: Settings,
    repos: list[BenchRepo],
    results_dir: Path,
    repetitions: int,
    fresh: bool,
    *,
    info: SandboxInfo,
    runtime: LLMRuntime,
    scanner: Scanner,
    stop: asyncio.Event,
    sha: str,
    run_holdout: RunHoldout | None = None,
) -> EvalReport | None:
    """Run every (repo, repetition) one after another, store each as it finishes, then write the report.

    Repetitions already stored as ``done`` are skipped unless ``fresh``; failed and timed-out ones run again.

    Args:
        engine: Engine.
        settings: Settings (publishing off, one job).
        repos: Repos to run.
        results_dir: ``evals/results``.
        repetitions: Runs per repo.
        fresh: Rerun repetitions that are already done.
        info: Checked sandbox.
        runtime: LLM runtime.
        scanner: Scan step.
        stop: Set on Ctrl+C.
        sha: BugProof commit for the metadata.
        run_holdout: Holdout runner; the real sandbox when None.

    Returns:
        The report, or None when interrupted before the end (stored repetitions are kept for the next start).
    """
    for repetition in range(1, repetitions + 1):
        for bench in repos:
            if not fresh and await asyncio.to_thread(is_done, results_dir, bench.name, repetition):
                logger.info("eval_run_skipped", extra={"repo": bench.name, "repetition": repetition, "reason": "done"})
                continue
            await ensure_queue_is_free(engine, settings)
            result = await run_repetition(
                engine,
                settings,
                bench,
                repetition,
                info=info,
                runtime=runtime,
                scanner=scanner,
                stop=stop,
                run_holdout=run_holdout,
            )
            if result is None:
                return None
            await asyncio.to_thread(save_run, results_dir, result)
    labels_path = results_dir / "labels.json"
    labels = (
        parse_labels(await asyncio.to_thread(labels_path.read_text, encoding="utf-8"))
        if await asyncio.to_thread(labels_path.is_file)
        else {}
    )
    stored = await asyncio.to_thread(load_runs, results_dir, repos, repetitions)
    report = build_report(stored, labels, build_metadata(settings, runtime, stored, sha, repetitions))
    await asyncio.to_thread(write_report, results_dir, report)
    return report
