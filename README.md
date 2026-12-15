# BugProof

**An evidence-first agentic bug finder: it reports a bug only after a generated test fails on the original code, and opens the fix as a draft PR after human approval.**

![A draft pull request opened by BugProof: the report header, the confirmation rule and a summary with one bug confirmed and fixed](docs/images/demo-pr-report.png)

[Live example PR](https://github.com/patelyogi2635-gif/bugproof-demo/pull/1) · Demo video (coming soon) · [Eval results](evals/results/results.md)

LLM code review often reports bugs that do not exist. BugProof makes the model prove each claim first. Anything it cannot prove is listed separately as an unverified suggestion.

## How it works

Give it a public Python repository that uses pytest. Each run goes through nine steps:

1. **Ingest:** check the repo through the GitHub API, pin one commit SHA and fetch only that commit.
2. **Map:** build a tree-sitter outline, an import graph and a hotspot ranking.
3. **Baseline:** install dependencies and run the repo's own tests in a Docker sandbox.
4. **Scan:** run ruff and bandit in a separate container. Their findings are leads, not bugs.
5. **Hunt and triage:** an LLM agent proposes bugs, each with cited evidence and the wrong value it predicts.
6. **Verify:** write a pytest test per hypothesis. It must fail twice on the original code and show the predicted value.
7. **Fix:** patch each confirmed bug, in at most 3 tries. The new test must pass and the full suite must not regress.
8. **Approve:** the run's owner reads the report, then approves or rejects it.
9. **Publish:** plain code, not the LLM, pushes a `bugproof/<run-id>` branch and opens a draft PR.

```mermaid
flowchart TB
    user(["Browser: React UI"])
    github["GitHub"]
    llm["LLM APIs: Groq, OpenRouter"]

    subgraph trusted["Trusted: BugProof's own code"]
        api["API (FastAPI)"]
        db[("Postgres: state and job queue")]
        worker["Worker: pipeline and agent graph"]
        api <--> db
        db <--> worker
    end

    subgraph sandbox["Untrusted: hardened Docker sandbox"]
        install["Install dependencies"]
        tests["Run tests, repros and fixes: no network"]
        scan["ruff and bandit: no network"]
        install -->|"network removed"| tests
    end

    proxy["Egress proxy: PyPI only"]
    pypi["PyPI"]

    user -->|"log in, submit, approve"| api
    api -->|"check repo, pin commit"| github
    github -->|"fetch pinned commit"| worker
    worker <-->|"prompts without secrets, validated answers"| llm
    worker -->|"repo copied in, no host mounts"| install
    worker -->|".py files only"| scan
    install --> proxy --> pypi
    worker ==>|"only after approval: branch and draft PR"| github
```

More detail: [how a bug gets confirmed and fixed](docs/ARCHITECTURE.md#how-a-bug-gets-confirmed-and-fixed).

## Results

The benchmark is 5 small repos with 8 seeded bugs, plus 1 clean control repo. The agent never sees the answers or the hidden holdout tests. Over 3 runs with real LLM calls:

- **No false confirms:** all 17 confirmed findings were real seeded bugs (100% precision).
- **71% mean recall** (62-88%).
- **All 17 fixes held up:** each passed a hidden holdout test, with 0 regressions.
- **Low cost:** on average about 9K tokens and under a minute per repo, on free LLM tiers.

| Metric | Mean | Min | Max |
|---|---|---|---|
| Recall (seeded bugs confirmed) | 0.71 | 0.62 | 0.88 |
| Precision, test-verified (raw) | 1.00 | 1.00 | 1.00 |
| Precision, test-verified (with labels) | 1.00 | 1.00 | 1.00 |
| Precision, LLM-only (all hypotheses) | 1.00 | 1.00 | 1.00 |
| False confirms on the clean repo | 0.00 | 0.00 | 0.00 |
| Fix rate (confirmed bugs with an accepted fix) | 1.00 | 1.00 | 1.00 |

*BugProof 0.10.0 at commit `4bf6c83`, 2026-12-13, Groq `openai/gpt-oss-120b` and `openai/gpt-oss-20b`. Metrics are pooled over all 6 repos per run, then summarized over the 3 runs.*

**Honest notes:**

- **The verifier's filtering is not measured yet.** The benchmark has no decoys (code that looks buggy but behaves as documented). LLM-only precision was also 100%: all 19 hypotheses pointed at a seeded bug.
- **Strictness cost recall.** In 2 of the 3 runs the verifier rejected the real `settings_merge` bug, because the repro test failed with a different value than the hunter had predicted. In the other run the hunter did not propose it, so that bug was never confirmed.
- **The hunter often stops at one bug.** In 4 of the 9 runs on repos with 2 seeded bugs, it proposed one hypothesis and missed the other bug.
- **The benchmark is tiny** (8 bugs, one model family). It shows that the pipeline works end to end, not real-world recall.

Per-repo numbers are in [results.md](evals/results/results.md). [docs/EVALS.md](docs/EVALS.md) explains the metrics and how to reproduce them.

## Engineering highlights

- **Evidence-first confirmation:** each hypothesis must cite documented intent (docstring, comment, type hint, test or README) or a Python language rule. The suspected line never counts ([decision 116](docs/DECISIONS.md#decision-116), [168](docs/DECISIONS.md#decision-168)).
- **Hardened sandbox:** tested in CI against [15 fixture repos](tests/sandbox/test_hostile.py), 11 of them hostile, including a fork bomb, a memory bomb, network calls and Docker socket access ([decision 68](docs/DECISIONS.md#decision-68)).
- **Postgres as the job queue:** `SKIP LOCKED` claims with leases, heartbeats and fencing tokens, so a killed worker's run is recovered and a stale worker cannot write ([decision 50](docs/DECISIONS.md#decision-50), [52](docs/DECISIONS.md#decision-52)).
- **Native tool calling with a JSON fallback:** models without tool support use validated JSON actions instead ([decision 153](docs/DECISIONS.md#decision-153)).
- **Publishing through the Git Data API:** the token travels only in an HTTPS header, never through a git command, a git config or the cloned repo. Retries are idempotent ([decision 141](docs/DECISIONS.md#decision-141)).
- **Multi-user by design:** GitHub OAuth with PKCE, CSRF checks, daily quotas, and a 404 for anyone else's run so IDs cannot be probed ([decision 173](docs/DECISIONS.md#decision-173), [177](docs/DECISIONS.md#decision-177)).
- **No LangGraph:** the agent graph is plain async functions and one transition table, which avoids 20+ transitive packages and their CVEs ([decision 114](docs/DECISIONS.md#decision-114)).

## Security model

- **Repo code is untrusted.** It runs only in containers with a read-only root, no capabilities, a non-root user, resource limits and no host mounts. The network is removed before any test runs.
- **Repo text is untrusted.** It reaches the LLM marked as data, and the agent's tools are read-only and limited to the repo.
- **LLM output is untrusted.** Answers are validated with Pydantic. Generated tests and patched code run only in the sandbox.
- **Secrets stay out of reach.** The LLM and the sandbox never receive tokens or keys, and a guard checks outgoing prompts for them.
- **Nothing is published without approval.** Publishing is off by default, limited to allowlisted repos, and only opens draft PRs. It never writes to the default branch.

## Quick start

BugProof runs locally today; a hosted version is planned. The commands are for Windows PowerShell.

**Prerequisites:** [Docker Desktop](https://www.docker.com/products/docker-desktop/), [uv](https://docs.astral.sh/uv/), Node.js 24, Git, and a free [Groq API key](https://console.groq.com/keys).

**1. Get the code**

```powershell
git clone https://github.com/patelyogi2635-gif/bugproof.git
cd bugproof
uv sync
Copy-Item .env.example .env
```

**2. Create a GitHub OAuth app** for the login: GitHub > Settings > Developer settings > OAuth Apps > New OAuth App.

- Homepage URL: `http://localhost:5173`
- Authorization callback URL: `http://localhost:5173/api/auth/callback`

**3. Fill in the Required section of `.env`**

```
POSTGRES_PASSWORD=<a local password, letters and digits>
BUGPROOF_DATABASE_URL=postgresql+asyncpg://bugproof:<the same password>@127.0.0.1:5432/bugproof
BUGPROOF_GROQ_API_KEY=<your Groq key>
BUGPROOF_AUTH_GITHUB_CLIENT_ID=<OAuth app client ID>
BUGPROOF_AUTH_GITHUB_CLIENT_SECRET=<OAuth app client secret>
BUGPROOF_AUTH_ADMIN_GITHUB_LOGINS=<your GitHub login>
```

`BUGPROOF_GITHUB_TOKEN` (read-only, raises GitHub's limit of 60 requests per hour) and `BUGPROOF_OPENROUTER_API_KEY` (fallback for small steps) are optional.

**4. Start Postgres and the proxy, build the sandbox image**

```powershell
docker compose up -d postgres egress-proxy
docker build -t bugproof-sandbox:2 docker/sandbox
docker compose ps
```

When `postgres` shows as `healthy`, create the tables:

```powershell
uv run alembic upgrade head
```

**5. Run the API, the worker and the UI**, each in its own terminal from the repo root:

```powershell
uv run uvicorn app.main:create_app --factory --reload
```

```powershell
uv run python -m app.worker
```

```powershell
cd web
npm ci
npm run dev
```

Open http://localhost:5173, log in with GitHub, paste a repository URL and follow the run live. To let BugProof open draft PRs on your own repo, see [publishing](docs/DEVELOPMENT.md#publishing-fixes-as-a-draft-pull-request).

**Run the tests**

```powershell
# Fast suite: no Docker or database needed
uv run pytest -m "not network and not db and not docker"

# Full suite: needs the services and the image from step 4
$env:BUGPROOF_TEST_DATABASE_URL = "postgresql+asyncpg://bugproof:<POSTGRES_PASSWORD>@127.0.0.1:5432/bugproof_test"
uv run pytest -m "not network"
```

Web checks, real-LLM tests and dev tools are in [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).

## Limits

- BugProof targets libraries and utility code with pytest tests. Apps whose tests need services, network or secrets can't run in the sandbox (by design), so it reports scanner leads only. If the suite still runs but some tests fail, the bug hunt goes ahead.
- Only bugs whose intended behavior is documented (docstring, comment, type hint, existing test or docs), or that break a Python language rule, can be confirmed.
- Evals match findings by file and function, so a finding can get credit for naming the right function for the wrong reason.
- A repo's own `conftest.py` runs with the tests, so a hostile repo could fake its own results. It cannot leave the sandbox, and a human reviews every fix.
- Supported today: public repos, Python 3.12 and 3.13, up to 50 MB and 3,000 files by default.

## Project layout

```
app/
  core/       settings, errors, logging, database, process control
  auth/       GitHub OAuth, sessions, CSRF, ownership
  repos/      GitHub inspection, pinned clone, safe paths
  repomap/    tree-sitter outline, import graph, hotspots
  runs/       run state machine, events (SSE), findings API
  worker/     Postgres queue, leases, pipeline
  sandbox/    hardened Docker runner
  scanners/   ruff and bandit
  llm/        provider chain, rate limits, token budget
  agent/      hunt, triage, verify, fix
  report/     JSON and Markdown reports
  publish/    approval, Git Data API, draft PRs
web/          React UI
evals/        seeded-bug benchmark, runner, results
docker/       sandbox image, egress proxy config
migrations/   Alembic
tests/        unit, database, Docker and hostile-repo tests
```

- [Architecture](docs/ARCHITECTURE.md): pipeline, agent graph, components, security design
- [Decision log](docs/DECISIONS.md): what was decided, why, and the alternatives
- [Phases](docs/PHASES.md): build history, test gates and known gaps

## Tech stack

Python, FastAPI, PostgreSQL (SQLAlchemy Core, asyncpg, Alembic), Docker, httpx, Pydantic, tree-sitter, pytest, ruff, bandit, Groq and OpenRouter (free tiers), React, TypeScript, Vite, GitHub Actions.
