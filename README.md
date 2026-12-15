# BugProof

Evidence-first agentic bug finder for GitHub Python repositories. It only reports a bug once it has written a failing test that reproduces it, and delivers fixes as draft pull requests after human approval.

Status: early development. See `docs/PHASES.md`.

## Run locally (Windows PowerShell)

Needs Docker Desktop for Postgres and the test sandbox.

```powershell
uv sync
Copy-Item .env.example .env   # then fill in the Required section
docker compose up -d postgres egress-proxy
docker compose ps
docker build -t bugproof-sandbox:2 docker/sandbox
uv run alembic upgrade head
uv run uvicorn app.main:create_app --factory --reload
```

Wait until `docker compose ps` shows the container as `healthy`. Then open http://localhost:8000/docs and check http://localhost:8000/health/ready.

### The web UI and GitHub login

Every run belongs to the GitHub user who started it, so the API needs a login. Create a GitHub OAuth App (github.com > Settings > Developer settings > OAuth Apps > New OAuth App) with homepage `http://localhost:5173` and callback URL `http://localhost:5173/api/auth/callback`, then set in `.env`:

```
BUGPROOF_AUTH_GITHUB_CLIENT_ID=<client ID>
BUGPROOF_AUTH_GITHUB_CLIENT_SECRET=<client secret>
BUGPROOF_AUTH_ADMIN_GITHUB_LOGINS=<your GitHub login>
```

In a new terminal, start the UI (Node 24). Vite serves it on http://localhost:5173 and forwards `/api/*` to the API on port 8000, so the browser sees one origin and the session cookie stays first-party:

```powershell
cd web
npm ci
npm run dev
```

Log in with GitHub, paste a repository URL, and follow the run live. The session is an HttpOnly `__Host-bugproof_session` cookie. Every POST needs the `X-CSRF-Token` from `GET /auth/me` and an allowed `Origin` (the UI sends both). Each user sees only their own runs (admins see all). Each user may start `BUGPROOF_RUNS_PER_USER_PER_DAY` runs per UTC day (default 3), and everyone together `BUGPROOF_RUNS_GLOBAL_PER_DAY` (default 50), so a public demo cannot use up the free Groq quota. `BUGPROOF_AUTH_ALLOWED_GITHUB_LOGINS` limits who can log in at all.

In a second terminal, start the worker that executes runs (clone the pinned commit, build the repo map, run the repo's own tests in the sandbox, scan, then hunt and verify bugs with the LLM). It checks Docker, the sandbox image and the proxy network first and exits with code 2 if one is missing:

```powershell
uv run python -m app.worker
```

Through the API (after logging in, `/docs` sends the cookie, but POSTs also need the CSRF header): create a run with `POST /runs`, watch it live with `curl.exe -N http://localhost:8000/runs/<id>/events`, read the map with `GET /runs/<id>/map`, the test baseline with `GET /runs/<id>/baseline` (add `?outcome=failed` for only the failing tests), findings with `GET /runs/<id>/findings?source=agent&status=confirmed`, one finding's proof (cited evidence, repro test, failure output, fix) with `GET /runs/<id>/findings/<seq>`, and the report of a finished run with `GET /runs/<id>/report` (`?format=markdown` for the pull request text). Ctrl+C stops the worker gracefully; a second Ctrl+C stops it at once (another worker recovers its runs when their leases expire).

## Publishing fixes as a draft pull request

Publishing is off by default. To publish to your own repository, set these in `.env` for both the API and the worker:

```
BUGPROOF_PUBLISH_ENABLED=true
BUGPROOF_PUBLISH_ALLOWED_REPOS=["you/your-throwaway-repo"]
BUGPROOF_PUBLISH_GITHUB_TOKEN=<fine-grained PAT: only that repo; Contents and Pull requests read and write>
```

A run whose fixes were accepted then ends `awaiting_approval`. Read its report in the UI, then press **Approve and open a draft PR** or **Reject**. Only the run's owner (or an admin) can do this (`POST /runs/<id>/approve` and `/reject` with the session cookie and the CSRF header).

The worker re-checks the allowlist and the token's push access. It then rebuilds the reviewed changes from the pinned commit, adds the repro tests under `tests/bugproof/`, and opens a **draft** PR from `bugproof/<run-id>` to the default branch. The default branch is never written. Approving again returns the same PR. `POST /runs/<id>/reject` ends the run without publishing.

**Live example:** [patelyogi2635-gif/bugproof-demo#1](https://github.com/patelyogi2635-gif/bugproof-demo/pull/1) is a draft PR opened by BugProof on a throwaway repo: the report (evidence, failing test, patch), the fix and the repro test under `tests/bugproof/`.

![The draft PR opened by BugProof, with the report header and summary table](docs/images/demo-pr-report.png)

*The draft PR: the report header, the confirmation rule and the summary (1 bug confirmed and fixed).*

![The failing repro test, its failure on the original code and the fix diff](docs/images/demo-pr-diff.png)

*The proof and the fix: the repro test, its failure on the original code (the last partial chunk `[5]` is dropped), and the one-line patch.*

## How a bug gets confirmed

After the baseline and the static scan, an agent graph runs in the worker:

```mermaid
flowchart LR
    hunt -->|budget, deadline or no hypotheses| report
    hunt --> triage
    triage -->|stopped| report
    triage --> verify
    verify -->|nothing to fix or out of budget| report
    verify --> fix
    fix --> report
```

The hunter reads the repo map, scanner leads and the test baseline (read-only tools only) and proposes hypotheses. Each one cites evidence (a docstring, type hint, test, comment or README line, or a Python language rule; the cited line must really be one, so implementation code, including the suspected line itself, never counts) and predicts what the buggy code actually returns or raises. The verifier writes a small pytest file and runs it against the original code in the sandbox container that ran the baseline. Before each run the repo is restored and scratch space is wiped, and after it the environment is checked for tampering. A finding is **confirmed** only when the test fails twice and its output shows the predicted actual value. Every other outcome is **rejected** with a reason (`unexpected_failure`, `collection_error`, `passes`, ...), and findings the budget did not reach stay **unverified**.

The fixer then patches confirmed bugs one at a time with small search/replace edits that the host checks (allowed files, size caps, syntax) and applies. A fix is accepted only when the failing test now passes, earlier fixed bugs' tests still pass, and the repository's full suite has no new failures with every test that passed in the baseline still passing. It gets three attempts, each seeing why the last one failed. A patch that tries to detect the test run is refused; a patch that compares inputs with the test's own values or hardcodes its expected result is accepted but flagged for review. The report (`GET /runs/<id>/report`, or `?format=markdown`) shows each confirmed bug with its evidence, failing test, failure and patch side by side, then rejected hypotheses and unverified suggestions. See `docs/ARCHITECTURE.md` and decisions 114-139.

## Evals: does it find seeded bugs?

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

It needs Postgres, Docker, the sandbox image, the egress proxy and `BUGPROOF_GROQ_API_KEY`. Stop other workers first: the eval refuses to start while other runs are queued or running. Publishing is always off. Each finished repetition is stored in `evals/results/runs/<repo>-<n>.json`. A repetition stored as `done` is skipped on the next start, so a run stopped by Ctrl+C or by Groq's daily token limit continues where it stopped. Failed and timed-out repetitions run again. The results are written to `evals/results/results.json` (with the model names, BugProof version, git commit and date) and `evals/results/results.md` (the tables below, plus every unmatched confirmed finding with its repro test for manual review). CI runs the same harness with a scripted fake LLM (`tests/evals/test_harness.py`) and checks the benchmark itself in the sandbox (`tests/evals/test_benchmark_docker.py`); the real eval is never part of CI.

### Results (v0.10.0 baseline)

On a seeded-bug benchmark of 5 repos (8 bugs) plus a clean control, over 3 runs: 100% precision, 0 false confirms, 71% mean recall (62-88%), 17/17 confirmed bugs fixed with 0 regressions, all fixes passing hidden holdout tests, about 9K tokens and under a minute per repo.

BugProof 0.10.0 at commit `4bf6c83`, 2026-12-13, Groq `openai/gpt-oss-120b` and `openai/gpt-oss-20b`. Each metric is pooled over all 6 repos per run, then summarized over the 3 runs:

| Metric | Mean | Min | Max |
|---|---|---|---|
| Recall (seeded bugs confirmed) | 0.71 | 0.62 | 0.88 |
| Precision, test-verified (raw) | 1.00 | 1.00 | 1.00 |
| Precision, test-verified (with labels) | 1.00 | 1.00 | 1.00 |
| Precision, LLM-only (all hypotheses) | 1.00 | 1.00 | 1.00 |
| False confirms on the clean repo | 0.00 | 0.00 | 0.00 |
| Fix rate (confirmed bugs with an accepted fix) | 1.00 | 1.00 | 1.00 |

Over the 3 runs, the hunter proposed 19 hypotheses and the verifier confirmed 17 of them with a failing test. Per-repo detail (hypotheses, holdout, regressions, LLM calls, tokens, time) is in [evals/results/results.md](evals/results/results.md).

**Honest notes:**

- The benchmark has no decoy repos yet: code that looks buggy but behaves as documented. So it does not measure how many false claims the verifier filters out. LLM-only precision was also 100%: every hypothesis the hunter made pointed at a seeded bug.
- Strictness cost recall. In 2 of the 3 runs, the verifier rejected the real `settings_merge` bug with the verdict reason `unexpected_failure`: the repro test failed, but not with the wrong value the hunter had predicted, so it did not count as proof. In the third run the hunter did not propose it at all, so that bug was never confirmed.
- The hunter often proposes only one bug per repo. In 4 of the 9 runs on repos with 2 seeded bugs, it proposed one hypothesis and missed the other bug.
- The benchmark is tiny (8 bugs) and uses one model family, so these numbers show that the pipeline works end to end, not real-world recall.
- Only bugs whose intended behavior is documented (docstring, comment, type hint, existing test or docs) can be confirmed. This follows from the evidence rule.
- Matching by file and function can credit a finding that names the right function for the wrong reason.

**Reproduce** (Postgres, Docker Desktop and `BUGPROOF_GROQ_API_KEY` in `.env`; stop any other worker first):

```powershell
docker compose up -d postgres egress-proxy
docker build -t bugproof-sandbox:2 docker/sandbox
uv run alembic upgrade head
uv run python -m evals.run --repeat 3 --fresh
Get-Content evals/results/results.md
```

`--fresh` reruns repetitions that are already stored. Without it, the command resumes and only runs the missing ones. A full `--repeat 3` uses about 160K Groq tokens. If Groq's daily limit stops it, run the same command again the next day, without `--fresh`. LLM output varies, so expect numbers near these, not identical.

## Tests

```powershell
$env:BUGPROOF_TEST_DATABASE_URL = "postgresql+asyncpg://bugproof:<POSTGRES_PASSWORD from .env>@127.0.0.1:5432/bugproof_test"
uv run pytest -m "not network"
```

Tests never read `.env`; they only need `BUGPROOF_TEST_DATABASE_URL`. Docker tests need the sandbox image and the egress proxy (see above). Without Docker, skip database and sandbox tests: `uv run pytest -m "not network and not db and not docker"`.

Run a repository's tests in the sandbox by hand: `uv run python -m app.sandbox <repo folder>` (`--json` for the full report, `--sweep` to remove leftover sandbox containers).

Send a test prompt through the LLM layer (needs `BUGPROOF_GROQ_API_KEY` and/or `BUGPROOF_OPENROUTER_API_KEY` in `.env`): `uv run python -m app.llm "What is 2 + 2?"` (`--provider groq|openrouter` to use one provider, `--schema` for validated structured output, `--untrusted <file>` to attach a file as untrusted content, `--json` for machine-readable output, `--probe-openrouter` to find free OpenRouter models that answer with `data_collection: deny`). The LLM smoke tests (`-m network`) run only when `BUGPROOF_TEST_GROQ_API_KEY` / `BUGPROOF_TEST_OPENROUTER_API_KEY` are set. With the Groq key, Postgres and Docker, `uv run pytest tests/agent/test_agent_network.py -m network` runs the whole agent with real Groq on the seeded fixture `tests/agent/fixtures/seeded/`, expects its off-by-one bug to be confirmed and fixed, and prints the Markdown report (add `-s` to see it). `uv run pytest tests/publish/test_publish_network.py -m network` opens a draft PR on a throwaway repository, then closes it and deletes the branch. It runs only when `BUGPROOF_TEST_PUBLISH_TOKEN` and `BUGPROOF_TEST_PUBLISH_REPO` (`owner/name`) are set.
