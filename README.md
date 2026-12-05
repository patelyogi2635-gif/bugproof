# BugProof

Evidence-first agentic bug finder for GitHub Python repositories. It only reports a bug once it has written a failing test that reproduces it, and delivers fixes as draft pull requests after human approval.

Status: early development. See `docs/PHASES.md`.

## Run locally (Windows PowerShell)

```powershell
uv sync
Copy-Item .env.example .env
uv run uvicorn app.main:app --reload
```

Open http://localhost:8000/docs.
