# Evals: does it find seeded bugs?

The latest numbers are in [evals/results/results.md](../evals/results/results.md), with a summary and honest notes in the [README](../README.md#results).

## Benchmark and metrics

`evals/repos/` holds a small benchmark: 5 tiny Python packages with 8 seeded bugs (off-by-one, wrong comparison, missing None or empty check, wrong default, swapped arguments; 4 written by hand, 4 mutmut-style mutations applied by hand) and 1 clean package with no bug, to count false confirms. Each package's own tests pass with the bug in place. Next to each package, `truth.json` names every bug (file, function, description, reference fix), and `holdout/` holds one hidden test per bug with different inputs. Neither is copied into the run, so the agent never sees them.

`uv run python -m evals.run` runs the real pipeline (worker, sandbox, static scan, real Groq) on each package, one at a time, and scores the stored results:

- **Matching rule:** a confirmed finding matches a seeded bug when it is in the same file and the same function. The function is worked out from the finding's line through the repo map, not taken from the name the model gave.
- **Recall:** seeded bugs confirmed / seeded bugs.
- **Precision (test-verified):** matching confirmed findings / confirmed findings. It is shown raw, and with your labels for unmatched findings (`evals/results/labels.json`: `"repo:file:function": "false_confirm" | "real_unseeded_bug"`).
- **LLM-only precision:** hypotheses that match a seeded bug / all hypotheses the hunter proposed. The gap to test-verified precision is what the verifier filters out.
- **False confirms:** confirmed findings on the clean package.
- **Fix rate:** confirmed findings with an accepted fix / confirmed findings.
- **Holdout:** every accepted fix is replayed on a fresh copy and must pass the hidden test. One that fails was special-cased to the repro's input.
- **Regressions:** the package's own tests that fail after the fixes.
- **Cost:** LLM calls and tokens per run from `llm_calls`, plus wall time.

```powershell
uv run python -m evals.run                   # every repo once; run it again to resume
uv run python -m evals.run --repeat 3        # 3 fresh runs per repo: mean and min-max
uv run python -m evals.run --repo money      # one repo (repeatable)
uv run python -m evals.run --fresh           # rerun repetitions that are already done
```

It needs Postgres, Docker, the sandbox image, the egress proxy and `BUGPROOF_GROQ_API_KEY`. Stop other workers first: the eval refuses to start while other runs are queued or running. Publishing is always off. Each finished repetition is stored in `evals/results/runs/<repo>-<n>.json`. A repetition stored as `done` is skipped on the next start, so a run stopped by Ctrl+C or by Groq's daily token limit continues where it stopped. Failed and timed-out repetitions run again. The results are written to `evals/results/results.json` (with the model names, BugProof version, git commit and date) and `evals/results/results.md` (the metric tables, plus every unmatched confirmed finding with its repro test for manual review). CI runs the same harness with a scripted fake LLM (`tests/evals/test_harness.py`) and checks the benchmark itself in the sandbox (`tests/evals/test_benchmark_docker.py`); the real eval is never part of CI.

## Reproduce the published results

Needs Postgres, Docker Desktop and `BUGPROOF_GROQ_API_KEY` in `.env`. Stop any other worker first.

```powershell
docker compose up -d postgres egress-proxy
docker build -t bugproof-sandbox:2 docker/sandbox
uv run alembic upgrade head
uv run python -m evals.run --repeat 3 --fresh
Get-Content evals/results/results.md
```

`--fresh` reruns repetitions that are already stored. Without it, the command resumes and only runs the missing ones. A full `--repeat 3` uses about 160K Groq tokens. If Groq's daily limit stops it, run the same command again the next day, without `--fresh`. LLM output varies, so expect numbers near these, not identical.
