# Development guide

Setup starts with the [Quick start](../README.md#quick-start) in the README. This page covers the rest: the API, sessions, publishing, the tests and the dev tools. Commands are for PowerShell, from the repo root.

## Services

- **API** (`uv run uvicorn app.main:create_app --factory --reload`): http://localhost:8000/docs, with health checks at `/health` and `/health/ready` (database reachable and migrated).
- **Worker** (`uv run python -m app.worker`): clones the pinned commit, builds the repo map, runs the repo's tests in the sandbox, scans, then hunts, verifies and fixes bugs. It first checks Docker, the sandbox image and the proxy network, and exits with code 2 if one is missing. Ctrl+C stops it gracefully; a second Ctrl+C stops it at once, and another worker recovers its runs when their leases expire.
- **UI** (`npm run dev` in `web/`): http://localhost:5173. Vite forwards `/api/*` to the API on port 8000, so the browser sees one origin and the session cookie stays first-party.

All settings are listed with their defaults in [.env.example](../.env.example).

## Sessions, ownership and quotas

- The session is an HttpOnly `__Host-bugproof_session` cookie. Every POST needs the `X-CSRF-Token` from `GET /auth/me` and an allowed `Origin`; the UI sends both.
- Each user sees only their own runs. Admins (`BUGPROOF_AUTH_ADMIN_GITHUB_LOGINS`) see all runs and skip the per-user quota.
- Each user may start `BUGPROOF_RUNS_PER_USER_PER_DAY` runs per UTC day (default 3), and everyone together `BUGPROOF_RUNS_GLOBAL_PER_DAY` (default 50), so a public demo cannot use up the free Groq quota.
- `BUGPROOF_AUTH_ALLOWED_GITHUB_LOGINS` limits who can log in at all.

## Using the API directly

Every `/runs` route needs the session cookie. After you log in through the UI, `/docs` sends the cookie, but POSTs also need the CSRF header.

| Request | What it returns |
|---|---|
| `POST /runs` | Creates a run (or returns your recent run of the same commit) |
| `GET /runs/<id>/events` | Live progress as server-sent events |
| `GET /runs/<id>/map` | The repo map |
| `GET /runs/<id>/baseline` | The repo's own test results (`?outcome=failed` for only the failing tests) |
| `GET /runs/<id>/findings` | Findings (`?source=agent&status=confirmed` for proven bugs) |
| `GET /runs/<id>/findings/<seq>` | One finding's proof: cited evidence, repro test, failure output, fix |
| `GET /runs/<id>/report` | The report of a finished run (`?format=markdown` for the pull request text) |
| `POST /runs/<id>/approve`, `/reject` | The human decision; owner or admin only |
| `GET /runs/<id>/publication` | The publish job and the draft PR link |

## Publishing fixes as a draft pull request

Publishing is off by default. To publish to your own repository, set these in `.env` for both the API and the worker:

```
BUGPROOF_PUBLISH_ENABLED=true
BUGPROOF_PUBLISH_ALLOWED_REPOS=["you/your-throwaway-repo"]
BUGPROOF_PUBLISH_GITHUB_TOKEN=<fine-grained PAT: only that repo; Contents and Pull requests read and write>
```

A run whose fixes were accepted then ends `awaiting_approval`. Read its report in the UI, then press **Approve and open a draft PR** or **Reject**.

The worker re-checks the allowlist and the token's push access. It then rebuilds the reviewed changes from the pinned commit, adds the repro tests under `tests/bugproof/`, and opens a **draft** PR from `bugproof/<run-id>` to the default branch. The default branch is never written. Approving again returns the same PR. Rejecting ends the run without publishing.

## Tests

```powershell
$env:BUGPROOF_TEST_DATABASE_URL = "postgresql+asyncpg://bugproof:<POSTGRES_PASSWORD from .env>@127.0.0.1:5432/bugproof_test"
uv run pytest -m "not network"
```

Tests never read `.env`; they only need `BUGPROOF_TEST_DATABASE_URL`. Docker tests need the sandbox image and the egress proxy. Without Docker, skip the database and sandbox tests: `uv run pytest -m "not network and not db and not docker"`.

Lint, formatting and the junk-settings check that CI also runs:

```powershell
uv run ruff check .
uv run ruff format --check .
uv run python -m scripts.run_with_junk_settings -m "not network and not db and not docker"
```

Web checks, from `web/`: `npm run typecheck; npm run lint; npm test; npm run build`. After an API change, run `uv run python -m scripts.export_openapi` in the repo root, then `npm run gen:api` in `web/`.

### Tests against real services

These are marked `network` and never run in CI. `uv run pytest tests/repos/test_clone.py -m network` clones a real public repo and needs no key. The others are skipped unless their variables are set:

| Command | Needs | What it does |
|---|---|---|
| `uv run pytest tests/llm -m network` | `BUGPROOF_TEST_GROQ_API_KEY` and/or `BUGPROOF_TEST_OPENROUTER_API_KEY` | One smoke test per LLM provider |
| `uv run pytest tests/agent/test_agent_network.py -m network -s` | The Groq key, Postgres, Docker | Runs the whole agent on a seeded fixture, expects the bug to be confirmed and fixed, prints the report |
| `uv run pytest tests/publish/test_publish_network.py -m network` | `BUGPROOF_TEST_PUBLISH_TOKEN`, `BUGPROOF_TEST_PUBLISH_REPO` (`owner/name`) | Opens a draft PR on a throwaway repo, then closes it and deletes the branch |

## Dev tools

**Sandbox:** `uv run python -m app.sandbox <repo folder>` runs a repository's tests in the sandbox (`--json` for the full report). `uv run python -m app.sandbox --sweep` removes leftover sandbox containers.

**LLM layer:** `uv run python -m app.llm "What is 2 + 2?"` sends a test prompt (needs an LLM key in `.env`).

| Option | Effect |
|---|---|
| `--provider groq` or `openrouter` | Use one provider |
| `--schema` | Ask for validated structured output |
| `--untrusted <file>` | Attach a file as untrusted content |
| `--json` | Machine-readable output |
| `--probe-openrouter` | Find free OpenRouter models that answer with `data_collection: deny` |

**Evals:** see [EVALS.md](EVALS.md).
