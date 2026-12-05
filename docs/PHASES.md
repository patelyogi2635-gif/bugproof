# Phases

Rule: finish one phase, pass its test gate in CI, get the user's go-ahead, then start the next.

## Current status
- Done before Phase 0: repo fetch prototype in `app/` (model.py, controller.py, routers.py, main.py). Tested manually on Windows on 2026-12-05: `/repos/inspect` and `/repos/fetch` work against `pallets/itsdangerous` (pinned SHA 672971d66a2ef9f85151e53283113f33d642dabd).
- Phase 0 built on 2026-12-05: `app/core/` (config, errors, logging, middleware), `/health`, 38 tests, CI workflow, `.gitattributes`, `.python-version`. Local gate passed (uv sync --locked, ruff check, ruff format --check, pytest: 38 passed). CI not run yet because the GitHub remote does not exist; the phase is done when CI is green on the PR.
- Known gaps left for Phase 1: the prototype controller still raises HTTPException (it already gets the standard error shape through the global handler, with code `http_error`); the prototype still has a few hardcoded numbers (httpx pool limits, backoff); `/repos/fetch` clones inside the request (moves to the worker in Phase 3).
- Next: push Phase 0, get CI green, then Phase 1.

## Phase table

| # | Phase | Build | Test gate (done when) | Status |
|---|---|---|---|---|
| 0 | Foundation | `app/core/` (config.py, errors.py with AppError + ErrorCode + handlers, logging.py with JSON logs and request_id middleware), `/health`, ruff, pytest, GitHub Actions CI | Every error response has the same shape; logs carry request_id; CI green | local gate passed, waiting for CI |
| 1 | Ingest | Move the prototype into `app/repos/`, switch to AppError and Settings from core | Unit tests with httpx MockTransport (URL parsing, 404, rate limit, retry on 503, size limits); one real clone test marked `network`; path-escape tests | todo |
| 2 | Repo map | `app/repomap/`: tree-sitter outline per file (classes, functions, signatures), import graph, hotspot ranking | Fixture repo gives the exact expected map; malformed .py files do not crash it; runs in `asyncio.to_thread` | todo |
| 3 | Runs + worker | `app/runs/`: Postgres tables (runs, findings, events), ARQ worker (`worker.py`), `POST /runs` returns run_id, SSE progress stream, docker-compose for postgres + redis | Status moves queued -> running -> done/failed; a killed worker leaves the run failed, not stuck; 10 concurrent runs stay isolated | todo |
| 4 | Sandbox | `app/sandbox/`: one Docker container per run, install deps (uv), run pytest with JUnit XML, parse results | Passing and failing fixture repos report correctly; infinite loop times out; network blocked during tests; writes outside the repo fail; non-root user | todo |
| 5 | Static scan | `app/scanners/`: ruff, mypy, bandit, Semgrep CE, pip-audit, gitleaks, all normalized to one Finding schema | Fixture with planted issues gives exactly the expected findings | todo |
| 6 | LLM layer | `app/llm/`: LiteLLM fallback chain (Groq -> OpenRouter free -> Gemini free), rate limiter, token budget, Pydantic-validated structured output, retries | Fake LLM tests: normal case, 429 triggers fallback, invalid JSON triggers retry then clean failure | todo |
| 7 | Agent graph | `app/agent/`: LangGraph hunter -> verifier (Send fan-out, bounded) -> fixer (max 3 tries); whitelisted tools (read_file, search_code, run_tests, write_file, all scoped to the repo); Postgres checkpointer; interrupt() before publish | Scripted fake-LLM tests are fully reproducible; then a real end-to-end run finds a seeded bug | todo |
| 8 | Publish | `app/publish/`: GitHub token (fine-grained PAT first, GitHub App later), branch `bugproof/<run-id>`, commit fixes + repro tests, push, open draft PR with the report as the body | Real draft PR on the user's own throwaway repo; never touches main | todo |
| 9 | Evals + observability | `evals/`: seeded-bug benchmark (10-15 small Python repos, bugs via mutmut + hand-written), metrics (recall, precision, fix rate, regressions, tokens, time); Langfuse self-hosted; small eval job in CI | Metrics table in README, including LLM-only vs test-verified precision | todo |
| 10 | UI + deploy | React + Vite UI on Netlify, auth, live progress, API deploy, worker on a VM with Docker, demo video | A stranger can use the live link | todo |

## Testing approach
- Unit: pure functions, no network, milliseconds.
- Integration: real pieces wired together, outside services faked (httpx MockTransport, fixture repos, fake LLM).
- End-to-end: real run on a fixture repo, marked `e2e`.
- Agent tests use a fake LLM with scripted responses so CI is free, fast and deterministic. Real LLM runs belong to evals.
- Each phase covers normal, failure, concurrency and edge cases.
