# Architecture

## Pipeline

| Step | Name | Type | What it does |
|---|---|---|---|
| 1 | Ingest | code | Validate URL, GitHub API inspection, pin commit SHA, depth-1 fetch into a per-run workspace |
| 2 | Map the repo | code | tree-sitter outline, import graph, dependency files, CI workflows, hotspots |
| 3 | Setup and baseline | code (Phase 4); bounded agent later | Install deps in the sandbox, run the existing tests, store the baseline (`run_baselines`, `GET /runs/{id}/baseline`); a later agent may fix setup errors within a few attempts |
| 4 | Static scan | code | ruff (bug-focused rules) and bandit in their own no-network container, normalized into unverified findings (`GET /runs/{id}/findings`); mypy, Semgrep CE, pip-audit, gitleaks later if needed |
| 5 | Bug hunter + triage | agent | Reads the map, scan leads and baseline, calls read-only tools, proposes hypotheses with cited evidence and a predicted actual value; the small model ranks them when there are more than can be verified |
| 6 | Verifier | agent | Writes a minimal pytest per hypothesis and runs it against the original code in the still-open baseline container (full reset and tamper check around each run); confirmed only when it fails twice showing the predicted actual value, otherwise rejected with a reason. Bounded parallel LLM work, serialized test runs |
| 7 | Fixer | agent | Patches confirmed bugs one after another with search/replace edits that the host checks and applies (`difflib` diff); accepted only when the repro test (and earlier fixed repros) pass and the full suite has no new failures, with every baseline-passed test still passing; max 3 tries with the failure fed back; patches that detect the test run are refused, patches that may special-case the test input are flagged |
| 7b | Report | code | Built on request from the stored findings: confirmed and fixed (evidence, failing test, failure, patch next to each bug), confirmed not fixed, rejected, unverified suggestions; JSON or escaped Markdown (`GET /runs/{id}/report`) |
| 8 | Human approval | code | A run with accepted fixes, publishing on and its repo allowlisted ends `awaiting_approval`; the run's owner (or an admin) approves or rejects it in the UI: `POST /runs/{id}/approve` or `/reject` with the session cookie and the CSRF header (decisions 144, 179) |
| 9 | Publish | code | A publish job on its own Postgres queue (`publications`, same lease pattern). The worker replays the stored edits on the pinned commit's files (each diff must equal the reviewed one), adds one repro test per fix under `tests/bugproof/`, and writes through the GitHub Git Data API (blobs, tree, commit, `bugproof/<run-id>` ref, draft PR with the escaped report as body). Writes are paced; every step is safe to repeat (decisions 141-152) |

## Agent graph

```mermaid
flowchart LR
    hunt[hunt] -->|stopped| report
    hunt -->|no hypotheses| report
    hunt -->|always| triage[triage]
    triage -->|stopped| report
    triage -->|always| verify[verify]
    verify -->|nothing to fix| report[report]
    verify -->|out of budget| report
    verify -->|always| fix[fix]
    fix -->|always| report
    report --> END((end))
```

`TRANSITIONS` in `app/agent/controller.py` is the single source of these edges: rows `(node, condition, next)` are read top to bottom and the first condition that holds wins. "stopped" means a stop reason is set: token budget, LLM call limit, soft deadline or an unusable sandbox session. "nothing to fix" means fixing is off or no confirmed finding is waiting for a fix; "out of budget" means a stop reason other than the verify deadline (the fix phase has its own deadline, so a slow verification still leaves time to fix). Each node is a named function (`hunt_node`, `triage_node`, `verify_node`, `fix_node`, `report_node`), and `run_graph` emits `step_started` / `step_finished` around it. Checkpoints: `triage` stores every hypothesis as an unverified finding, `verify` stores each verdict, `fix` stores each fix outcome, `report` stores the summary; a retried attempt starts at `hunt` (nothing stored), `verify` (hypotheses stored, decided ones skipped, then `fix` replays the accepted patches and fixes the rest) or ends at once (summary done).

## How a bug gets confirmed and fixed

The hunter reads the repo map, scanner leads and the test baseline (read-only tools only) and proposes hypotheses. Each one cites evidence (a docstring, type hint, test, comment or README line, or a Python language rule; the cited line must really be one, so implementation code, including the suspected line itself, never counts) and predicts what the buggy code actually returns or raises. The verifier writes a small pytest file and runs it against the original code in the sandbox container that ran the baseline. Before each run the repo is restored and scratch space is wiped, and after it the environment is checked for tampering. A finding is **confirmed** only when the test fails twice and its output shows the predicted actual value. Every other outcome is **rejected** with a reason (`unexpected_failure`, `collection_error`, `passes`, ...), and findings the budget did not reach stay **unverified**.

The fixer then patches confirmed bugs one at a time with small search/replace edits that the host checks (allowed files, size caps, syntax) and applies. A fix is accepted only when the failing test now passes, earlier fixed bugs' tests still pass, and the repository's full suite has no new failures with every test that passed in the baseline still passing. It gets three attempts, each seeing why the last one failed. A patch that tries to detect the test run is refused; a patch that compares inputs with the test's own values or hardcodes its expected result is accepted but flagged for review. The report (`GET /runs/<id>/report`, or `?format=markdown`) shows each confirmed bug with its evidence, failing test, failure and patch side by side, then rejected hypotheses and unverified suggestions. See decisions 114-139.

![The failing repro test, its failure on the original code and the fix diff](images/demo-pr-diff.png)

*From the [example PR](https://github.com/patelyogi2635-gif/bugproof-demo/pull/1): the repro test, its failure on the original code (the last partial chunk `[5]` is dropped), and the one-line patch.*

## Components
- API: FastAPI. Validates input, creates runs, streams progress with SSE, serves reports.
- Worker: `python -m app.worker`, claims runs from a Postgres queue (`FOR UPDATE SKIP LOCKED`, leases, heartbeat, fencing, sweeper) and executes them; never runs repo code itself.
- Sandbox (`app/sandbox`): one hardened Docker container per run attempt, driven through the docker CLI (decisions 65-77). Read-only root, all capabilities dropped, no-new-privileges, non-root, CPU / memory / pids / file / output limits, size-capped tmpfs only, no host mounts or host env (the repo goes in as a tar stream). Dependencies install through an allowlisting egress proxy (PyPI only) on an internal network; then the network is removed and leftover processes are killed before tests run. Hard timeouts; the container is always removed, and a label sweeper removes orphans.
- Orchestration (`app/agent`): plain async node functions plus one transition table (decision 114), see the graph below. Checkpoints are fenced writes in Postgres; a retried attempt resumes from them.
- Agent tools (whitelist, read-only, all scoped to the repo folder): read_file, search_code (literal), get_repo_map, get_findings, get_baseline, called with native tool calling on models that support it (Groq) and as JSON actions on the others (decisions 115, 153); each step answers through its own answer tool. No shell, git, network, docker or write tool. Test code and patches written by the LLM run only in the sandbox session; the host only parses them with `ast` and applies patch text with string operations (decision 129).
- Report (`app/report`): built on request from Postgres once the analysis finished (`done` or any approval or publish state), as JSON or Markdown that is safe to use as a pull request body (decision 136).
- Auth (`app/auth`): GitHub OAuth login (code + state + PKCE, no scope, the user's token revoked right after reading the profile), server-side sessions in Postgres (`users`, `sessions`, `login_states`; migration 0009), the `current_user` dependency with the CSRF check, and the run-ownership dependency used by every `/runs/{id}/*` route (decisions 171-184).
- Web UI (`web/`): React + Vite + TypeScript. Pages: submit, my runs, run detail with the live SSE timeline, report and approval, finding detail. It reaches the API only through a same-origin `/api` proxy (Vite in dev, Netlify in production). Repository text is rendered as text; free-text fields go through a Markdown renderer with raw HTML off and sanitized output. API types are generated from the committed OpenAPI snapshot.
- Publish (`app/publish`): approve/reject endpoints, the `publications` queue, and the publish job. It only uses its own httpx client with the publish token, created in the worker. No git binary, clone or subprocess is involved, and the token never leaves the `Authorization` header (decisions 141-152).
- Static scan (`app/scanners`): ruff + bandit in a second hardened container per attempt with no network and only the repo's `.py` files; their JSON is treated as hostile input (decisions 93-100).
- Storage: Postgres (runs, which are also the job queue; `publications`, the publish job queue; findings with their `finding_evidence` and `finding_fixes`; events; repo map cache; test baselines; `llm_calls`; the agent summary on the run).
- Observability: structured logs with run_id; `llm_calls` (one row per LLM call: step, model, status, tokens, latency, never prompt text) is the cost and trace record. Langfuse is not used (decision 164).
- Evals (`evals/`): a seeded-bug benchmark (`evals/repos/<name>/repo`, `truth.json`, hidden `holdout/` tests) and `python -m evals.run`. It starts a worker with a local copy step instead of the clone, runs each repo through the real pipeline one at a time, scores the stored findings against the truth, replays accepted fixes against the holdout tests in a fresh sandbox, and writes `evals/results/` (decisions 159-167).

## Security design
- Repo content is data, never instructions. Prompts wrap file contents clearly as untrusted input.
- The LLM never sees credentials. Publishing is plain code after approval. The publish token lives only in the worker's publish client header, is part of the LLM outgoing secret guard, and is redacted from GitHub error text. Settings validation errors never echo input values.
- Publishing is off by default. When it is on, it only goes to allowlisted repos, only after a check that the token can push, never to the default branch, and only as draft PRs. Approve/reject need a logged-in owner (or admin), an allowed `Origin` and the session's CSRF token (Phase 10a, decisions 173-179).
- Sandbox limits as above; the API and worker hosts never execute repo code.
- Token and step budgets per run stop runaway agents.

## Tech stack

| Layer | Pick | Alternatives |
|---|---|---|
| Orchestration | Plain async node functions + transition table (decision 114) | LangGraph (dependency, CVE and psycopg cost), PydanticAI |
| LLM routing | Own thin httpx client for OpenAI-compatible `/chat/completions` (decision 103) | LiteLLM, provider SDKs |
| Models | Groq free (gpt-oss-120b, gpt-oss-20b for cheap steps), OpenRouter `:free` with `data_collection: deny`, small steps only by default (decisions 104, 112, 120, 154) | Other free tiers that do not train on data; Gemini free tier excluded (trains on prompts) |
| API | FastAPI + SSE | — |
| Queue | Postgres `SKIP LOCKED` queue on the runs table (decision 50) | ARQ (maintenance-only), SAQ, Dramatiq, Celery, Procrastinate |
| Database | PostgreSQL | MongoDB |
| Sandbox | Docker CLI via subprocess (decision 65), own image with baked Pythons, squid egress proxy | Docker SDK for Python, gVisor (runsc), Firecracker, self-hosted E2B |
| Code understanding | tree-sitter + ripgrep | Qdrant embeddings later |
| Static analysis | ruff, bandit (Phase 5, decision 93) | mypy, Semgrep CE, pip-audit, gitleaks, pyright, osv-scanner |
| Testing | pytest, pytest-asyncio, pytest-timeout, coverage.py; evals with a seeded benchmark and hand-applied mutations (decision 160) | mutmut, Hypothesis |
| GitHub | httpx for the REST API now; githubkit or PyGithub for publishing | — |
| Observability | Structured logs + `llm_calls` table (decision 164) | Langfuse (self-hosted), Arize Phoenix |
| UI | React + Vite on Netlify | Streamlit |
| Deploy | docker compose; API on a PaaS; worker on a free VM with Docker | Local run + recorded demo |
