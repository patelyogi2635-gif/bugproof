# BugProof

Evidence-first agentic bug finder for GitHub Python repositories. It only reports a bug once it has written a failing test that reproduces it, and delivers fixes as draft pull requests after human approval.

Status: early development. See `docs/PHASES.md`.

## Run locally (Windows PowerShell)

Needs Docker Desktop for Postgres and the test sandbox.

```powershell
uv sync
Copy-Item .env.example .env
docker compose up -d postgres egress-proxy
docker compose ps
docker build -t bugproof-sandbox:1 docker/sandbox
uv run alembic upgrade head
uv run uvicorn app.main:create_app --factory --reload
```

Wait until `docker compose ps` shows the container as `healthy`. Then open http://localhost:8000/docs and check http://localhost:8000/health/ready.

In a second terminal, start the worker that executes runs (clone the pinned commit, build the repo map):

```powershell
uv run python -m app.worker
```

Create a run with `POST /runs`, watch it live with `curl.exe -N http://localhost:8000/runs/<id>/events`, and read the map with `GET /runs/<id>/map`. Ctrl+C stops the worker gracefully; a second Ctrl+C stops it at once (another worker recovers its runs when their leases expire).

## Tests

```powershell
$env:BUGPROOF_TEST_DATABASE_URL = "postgresql+asyncpg://bugproof:bugproof_dev_only@127.0.0.1:5432/bugproof_test"
uv run pytest -m "not network"
```

Docker tests need the sandbox image and the egress proxy (see above). Without Docker, skip database and sandbox tests: `uv run pytest -m "not network and not db and not docker"`.

Run a repository's tests in the sandbox by hand: `uv run python -m app.sandbox <repo folder>` (`--json` for the full report, `--sweep` to remove leftover sandbox containers).
