# Decision log

Newest at the bottom. Each entry: decision, why, alternatives considered.

1. Positioning: evidence-first bug finder (2026-12-05). Every confirmed bug needs a failing test; fixes ship as draft PRs after human approval. Why: LLM code review produces made-up bugs; proving them is the differentiator versus CodeRabbit, OpenHands, SWE-agent and Copilot. Alternative: broad "review everything" agent (rejected: cannot compete, weak portfolio signal).
2. v1 scope: public Python repos with pytest, size-limited (2026-12-05). Why: a narrow scope that works end to end beats a broad one that half works.
3. Free and open-source only; free hosted LLM APIs only, no local models (2026-12-05). Groq primary, OpenRouter free and Gemini free as fallbacks via LiteLLM. Why: user constraint. Consequence: strict token budgets and repo-map-based context.
4. Write access (2026-12-05): push only where the user has granted access (fine-grained PAT, later a GitHub App). Repos the user does not own are report-only; fork + PR is a stretch goal. Never push to the default branch.
5. The LLM never holds the GitHub token; publishing is deterministic code after approval (2026-12-05). Why: repo files may contain prompt injection.
6. Repo fetch design (2026-12-05): inspect through the GitHub REST API first (repo metadata, resolve ref to a commit SHA, recursive tree listing with no downloads), enforce limits, then `git init` + `git fetch --depth 1 <sha>` + `git checkout --detach FETCH_HEAD`. Why: pinned, reproducible runs; reject big or non-Python repos before downloading; `.git` stays available for commit and push. Alternatives: tarball API (no git history), contents API (one call per file).
7. Git safety flags (2026-12-05): `GIT_TERMINAL_PROMPT=0`, `GCM_INTERACTIVE=never`, `GIT_LFS_SKIP_SMUDGE=1`, `GIT_CONFIG_NOSYSTEM=1`, `core.symlinks=false`, `protocol.file.allow=never`; token never placed in the clone URL; all agent file access goes through `resolve_inside_repo`.
8. Run git with `subprocess.run` inside `asyncio.to_thread` (2026-12-05). Why: `asyncio.create_subprocess_exec` raised NotImplementedError on Windows under `uvicorn --reload`, which surfaced as an empty 502 detail.
9. Controllers raise AppError, not HTTPException (2026-12-05, to implement in Phase 0/1). Why: the background worker calls the same controllers and has no HTTP layer.
10. PostgreSQL for runs, findings and LangGraph checkpoints; Redis + ARQ for the job queue (2026-12-05). Why: durable resumable runs and a new skill for the resume. Alternatives: MongoDB (known already), Celery, Dramatiq.
11. Repo map with tree-sitter + ripgrep before any embeddings (2026-12-05). Why: how real coding agents navigate code; cheaper on free-tier tokens. Qdrant embeddings only if evals show a need.
12. Use agents only where judgment is needed (2026-12-05): ingest, map, scan and publish are plain code; setup-fix, hunt, verify and fix use the LLM.
