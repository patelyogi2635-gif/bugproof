import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from app.agent.fixes import apply_edit
from app.sandbox.model import SandboxInfo, TestOutcome
from evals.controller import HOLDOUT_DIR, holdout_outcomes, load_benchmark, make_holdout_runner
from evals.model import BenchRepo
from tests.sandbox.docker_helpers import containers_of, small_settings

BENCHMARK = Path(__file__).resolve().parents[2] / "evals" / "repos"
REPOS = load_benchmark(BENCHMARK)


def prepared(bench: BenchRepo, target: Path, fixed: bool) -> Path:
    shutil.copytree(bench.repo_dir, target)
    (target / HOLDOUT_DIR).mkdir()
    for bug in bench.truth.bugs:
        shutil.copyfile(bench.holdout_dir / bug.holdout, target / HOLDOUT_DIR / bug.holdout)
        if not fixed:
            continue
        for index, edit in enumerate(bug.fix, start=1):
            path = target / edit.file
            text, problem = apply_edit(path.read_text(encoding="utf-8"), edit, index)
            assert problem is None, (bug.id, problem)
            path.write_text(text, encoding="utf-8", newline="\n")
    return target


@pytest.mark.timeout(300)
@pytest.mark.parametrize("bench", REPOS, ids=[repo.name for repo in REPOS])
async def test_holdouts_fail_on_the_seeded_bug_and_pass_after_the_reference_fix(
    bench: BenchRepo, sandbox_info: SandboxInfo, tmp_path: Path
) -> None:
    settings = small_settings(tmp_path / "workspaces")
    run = make_holdout_runner(sandbox_info, settings)
    run_id = uuid4()
    bug_ids = {bug.id for bug in bench.truth.bugs}

    buggy = await run(prepared(bench, tmp_path / "buggy", fixed=False), tmp_path, run_id)
    assert not isinstance(buggy, str), buggy
    own = [case for case in buggy if HOLDOUT_DIR not in case.nodeid]
    assert own and all(case.outcome == TestOutcome.PASSED for case in own), own
    holdout, regressions = holdout_outcomes(buggy, bench.truth.bugs, bug_ids)
    assert holdout == dict.fromkeys(bug_ids, False) and regressions == []

    if bug_ids:
        fixed = await run(prepared(bench, tmp_path / "fixed", fixed=True), tmp_path, run_id)
        assert not isinstance(fixed, str), fixed
        holdout, regressions = holdout_outcomes(fixed, bench.truth.bugs, bug_ids)
        assert holdout == dict.fromkeys(bug_ids, True) and regressions == []
    assert await containers_of(run_id, settings) == []
