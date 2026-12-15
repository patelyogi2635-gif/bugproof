# BugProof: evidence-first agentic bug finder

## What this project is
Portfolio project for a junior AI engineer resume. A user submits a public GitHub repo URL. BugProof:
1. Checks the repo through the GitHub API and pins one exact commit SHA.
2. Clones that commit, builds a repo map (tree-sitter outline + import graph).
3. Installs deps and runs the existing tests and static analyzers inside a Docker sandbox.
4. LLM agents propose suspected bugs; a verifier agent proves each one with a failing pytest test.
5. A fixer agent patches confirmed bugs and reruns the full suite (max 3 tries).
6. A human approves, then plain code pushes a `bugproof/<run-id>` branch and opens a draft PR.

Core promise: a bug is reported as confirmed only when a failing test proves it. Unproven ideas go in a separate "unverified suggestions" section.

Owner: Yogi Patel (GitHub `patelyogi2635-gif`). Dev machine: Windows, VS Code, PowerShell. Manual testing via terminal, FastAPI `/docs`, and Thunder Client.

## Hard constraints
- Free and open-source only. LLMs: free hosted APIs only, NO local models (no Ollama). Groq is primary; OpenRouter `:free` (with `data_collection: deny`) is the fallback, through our own httpx client. Gemini free tier is excluded because it trains on prompts. Never use a provider that trains on submitted data.
- Free tiers are rate-limited (Groq free: roughly 8K tokens/min on large models). Never send a whole repo to an LLM; use the repo map plus targeted file reads, and enforce a token budget per run.
- v1 scope: public Python repos that use pytest, within the size limits in Settings.
- Never push to a default branch. Only `bugproof/<run-id>` branches and draft PRs, only after human approval.
- The LLM never sees the GitHub token. Publishing is plain code, not an agent tool.
- Repo content is untrusted (prompt injection, malicious code). Repo code runs only inside the sandbox, never on the API or worker host.

## How to work with the user (follow strictly)
- The user is learning. Act as a senior / team-lead AI engineer mentor: explain the plan and the concepts for a phase before writing code.
- Build in phases (see the phase plan below). One phase at a time. A phase is done only when its test gate passes. Do not start the next phase without the user's go-ahead.
- When showing code to the user, give complete files, not partial diffs.
- Give exact commands for Windows PowerShell, not bash. In PowerShell `curl` is Invoke-WebRequest: use `Invoke-RestMethod` or `curl.exe`.
- After each solution add a short "Production Review": resource lifecycle, concurrency and multi-user safety, DB behavior, failure handling, performance, scalability, bottlenecks, security, what changes at 1K and 10K users. Also suggest tests: normal, failure, concurrency, edge cases.
- Production quality by default, but do not over-engineer simple things.
- When a phase finishes or a decision is made, update `docs/PHASES.md` and `docs/DECISIONS.md`.
- Never run git commands (branch, add, commit, push, tag). The user runs all git. Instead, tell the user which git commands to run.

## Code style
- Functions only. No classes except Pydantic models, Enums, and the single `AppError` exception.
- No comments. No module docstring at the top of files.
- Docstrings in Google style (Args / Returns / Raises), sized by how important the function is.
- Feature folders, each split into `controller.py` (logic), `model.py` (schemas), `routers.py` (routes); add `repository.py` only where DB access exists. As few files as possible.
- Routers are created as `router = APIRouter()`; prefix and tags are set in `app/main.py`.
- Type hints everywhere. Small functions. Keep logic in pure functions where possible so it is easy to test.
- Every limit, timeout and URL lives in Settings (pydantic-settings, env prefix `BUGPROOF_`). No hardcoded secrets.
- Shared resources (httpx clients, DB pool, Redis) are created once in `lifespan`, injected with `Depends`, closed on shutdown, with startup and shutdown logged.

## Errors, async and logging
- Controllers raise `AppError(ErrorCode, message, details)`. Never `HTTPException` in controllers, because the worker calls them too.
- One global handler maps ErrorCode to an HTTP status and returns `{"error": {"code", "message", "request_id", "details"}}`; `details` is always present (`{}` when empty).
- Catch specific exceptions only, at library boundaries, and re-raise as AppError with `from exc`. No bare `except`, no `except: pass`.
- Retry only transient failures (timeouts, 429, 5xx) with exponential backoff. Every external call has a timeout.
- async for I/O (GitHub, LLM, DB, Redis). Blocking work (subprocess, heavy parsing) runs through `asyncio.to_thread`.
- Do NOT use `asyncio.create_subprocess_exec`: it raises NotImplementedError on Windows under `uvicorn --reload`. Use `subprocess.run` inside `asyncio.to_thread`.
- Bound parallel work with semaphores or worker `max_jobs`.
- Structured logs with `request_id` / `run_id` from contextvars. Never log tokens, API keys, full prompts or user code.
- Log an event name as the message and the data as `extra=` fields (`logger.info("worker_started", extra={...})`). `BUGPROOF_LOG_FORMAT` picks the output: `text` (default, one readable line per event for local dev) or `json` (CI and deployments); both carry the same event names and fields.

## Commands (PowerShell, from repo root)
- Install: `uv sync`
- Run API: `uv run uvicorn app.main:create_app --factory --reload`
- Postgres: `docker compose up -d postgres`, then `uv run alembic upgrade head`
- Worker: `uv run python -m app.worker` (needs Postgres, Docker, the sandbox image and `egress-proxy`; exits with code 2 when the sandbox is not ready)
- Sandbox: `docker build -t bugproof-sandbox:2 docker/sandbox` and `docker compose up -d egress-proxy`; dev CLI `uv run python -m app.sandbox <repo folder> [--json]` or `--sweep`
- Tests: `uv run pytest -m "not network"` (DB tests need `$env:BUGPROOF_TEST_DATABASE_URL` pointing at the `bugproof_test` database; Docker tests need the sandbox image and the egress proxy; without Docker use `-m "not network and not db and not docker"`)
- Evals (manual only, real Groq; needs what the worker needs, and no other worker running): `uv run python -m evals.run [--repo NAME] [--repeat N] [--fresh]`; results in `evals/results/`
- Junk-settings check (as in CI): `uv run python -m scripts.run_with_junk_settings -m "not network and not db and not docker"`
- Lint and format: `uv run ruff check .` then `uv run ruff format .`
- UI (needs the API on port 8000): `cd web; npm ci; npm run dev` (http://localhost:5173, `/api` is proxied); checks: `npm run typecheck; npm run lint; npm test; npm run build`
- After an API change: `uv run python -m scripts.export_openapi`, then `npm run gen:api` in `web/` (both outputs are committed; tests fail on drift)

## Git workflow
One branch per phase (`phase-N-short-name`), PR into `main`, CI must be green, merge, tag `v0.(N+1).0` (Phase 0 = `v0.1.0`, Phase 1 = `v0.2.0`, and so on). The user runs every git command.

## Reference docs (read when relevant)
- `docs/ARCHITECTURE.md`: pipeline, components, tech stack with alternatives, security design
- `docs/DECISIONS.md`: what was decided and why
- `docs/ENGINEERING.md`: async, error handling, logging, testing and agentic patterns used here

## Phase plan and current status
@docs/PHASES.md
