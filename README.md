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

In a second terminal, start the worker that executes runs (clone the pinned commit, build the repo map, run the repo's own tests in the sandbox, scan, then hunt and verify bugs with the LLM). It checks Docker, the sandbox image and the proxy network first and exits with code 2 if one is missing:

```powershell
uv run python -m app.worker
```

Create a run with `POST /runs`, watch it live with `curl.exe -N http://localhost:8000/runs/<id>/events`, read the map with `GET /runs/<id>/map`, the test baseline with `GET /runs/<id>/baseline` (add `?outcome=failed` for only the failing tests), findings with `GET /runs/<id>/findings?source=agent&status=confirmed`, one finding's proof (cited evidence, repro test, failure output, fix) with `GET /runs/<id>/findings/<seq>`, and the report of a finished run with `GET /runs/<id>/report` (`?format=markdown` for the pull request text). Ctrl+C stops the worker gracefully; a second Ctrl+C stops it at once (another worker recovers its runs when their leases expire).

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

The hunter reads the repo map, scanner leads and the test baseline (read-only tools only) and proposes hypotheses. Each one cites evidence (a docstring, type hint, test, comment or README line, or a Python language rule) and predicts what the buggy code actually returns or raises. The verifier writes a small pytest file and runs it against the original code in the sandbox container that ran the baseline. Before each run the repo is restored and scratch space is wiped, and after it the environment is checked for tampering. A finding is **confirmed** only when the test fails twice and its output shows the predicted actual value. Every other outcome is **rejected** with a reason (`unexpected_failure`, `collection_error`, `passes`, ...), and findings the budget did not reach stay **unverified**.

The fixer then patches confirmed bugs one at a time with small search/replace edits that the host checks (allowed files, size caps, syntax) and applies. A fix is accepted only when the failing test now passes, earlier fixed bugs' tests still pass, and the repository's full suite has no new failures with every test that passed in the baseline still passing. It gets three attempts, each seeing why the last one failed. A patch that tries to detect the test run is refused; a patch that compares inputs with the test's own values or hardcodes its expected result is accepted but flagged for review. The report (`GET /runs/<id>/report`, or `?format=markdown`) shows each confirmed bug with its evidence, failing test, failure and patch side by side, then rejected hypotheses and unverified suggestions. See `docs/ARCHITECTURE.md` and decisions 114-139.

## Tests

```powershell
$env:BUGPROOF_TEST_DATABASE_URL = "postgresql+asyncpg://bugproof:<POSTGRES_PASSWORD from .env>@127.0.0.1:5432/bugproof_test"
uv run pytest -m "not network"
```

Tests never read `.env`; they only need `BUGPROOF_TEST_DATABASE_URL`. Docker tests need the sandbox image and the egress proxy (see above). Without Docker, skip database and sandbox tests: `uv run pytest -m "not network and not db and not docker"`.

Run a repository's tests in the sandbox by hand: `uv run python -m app.sandbox <repo folder>` (`--json` for the full report, `--sweep` to remove leftover sandbox containers).

Send a test prompt through the LLM layer (needs `BUGPROOF_GROQ_API_KEY` and/or `BUGPROOF_OPENROUTER_API_KEY` in `.env`): `uv run python -m app.llm "What is 2 + 2?"` (`--provider groq|openrouter` to use one provider, `--schema` for validated structured output, `--untrusted <file>` to attach a file as untrusted content, `--json` for machine-readable output, `--probe-openrouter` to find free OpenRouter models that answer with `data_collection: deny`). The LLM smoke tests (`-m network`) run only when `BUGPROOF_TEST_GROQ_API_KEY` / `BUGPROOF_TEST_OPENROUTER_API_KEY` are set. With the Groq key, Postgres and Docker, `uv run pytest tests/agent/test_agent_network.py -m network` runs the whole agent with real Groq on the seeded fixture `tests/agent/fixtures/seeded/`, expects its off-by-one bug to be confirmed and fixed, and prints the Markdown report (add `-s` to see it).
