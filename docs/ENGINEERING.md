# Engineering standards

## Async
- async for I/O only: GitHub API, LLM calls, Postgres.
- Blocking work goes to a thread with `asyncio.to_thread` (subprocess, tree-sitter on large repos, file walks).
- Bound parallel work:

```python
semaphore = asyncio.Semaphore(settings.max_parallel_verifications)


async def verify_with_limit(hypothesis: BugHypothesis) -> Verification:
    async with semaphore:
        return await asyncio.wait_for(verify_hypothesis(hypothesis), timeout=settings.verify_timeout_s)


results = await asyncio.gather(*(verify_with_limit(h) for h in hypotheses), return_exceptions=True)
```

- Every external call has a timeout.

## Error handling
One exception class plus an enum of codes:

```python
class ErrorCode(str, Enum):
    INVALID_REPO_URL = "invalid_repo_url"
    REPO_NOT_FOUND = "repo_not_found"
    REPO_LIMIT_EXCEEDED = "repo_limit_exceeded"
    GITHUB_RATE_LIMITED = "github_rate_limited"
    UPSTREAM_FAILED = "upstream_failed"
    CLONE_FAILED = "clone_failed"
    SANDBOX_UNAVAILABLE = "sandbox_unavailable"
    LLM_UNAVAILABLE = "llm_unavailable"


class AppError(Exception):
    def __init__(self, code: ErrorCode, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
```

- Controllers raise AppError; routers do not catch; one global handler builds the response.
- Catch specific exceptions at library boundaries and convert with `raise AppError(...) from exc`.
- Retry only transient failures.
- Inside the agent graph, a failing node records the failure in state (for example "unverified") and the run continues. Only fatal errors fail the run.

## Logging
- JSON logs; `request_id` and `run_id` added automatically through contextvars.
- INFO for lifecycle, WARNING for retries, ERROR via `logger.exception` for failures.
- Never log secrets, full prompts or user code. Log SHAs, counts and timings.

## Clean code
- Small single-purpose functions; pure functions for logic.
- Type hints everywhere; Pydantic models at every boundary (API input, LLM output, tool arguments).
- Dependency injection: resources created in lifespan and passed in.
- No magic numbers: limits live in Settings.

## Repo map (app/repomap)
- `build_repo_map(repo_root, settings)` is blocking; async code calls `await map_repo(...)`, which runs it in `asyncio.to_thread`. One tree-sitter `Parser` per call (parsers are not thread-safe); the `Language` is a shared constant.
- Output must be deterministic: sort everything, store relative POSIX paths only, never store times or absolute paths, bound work with caps rather than timeouts.
- Changing the map format: bump `REPO_MAP_SCHEMA_VERSION`, run `uv run pytest tests/repomap/test_golden.py --update-golden`, and review the golden diff in the PR.
- Repo text is untrusted: everything rendered for a prompt goes through `clean_text` (one line, printable, length-capped).
- Edge-case files (CRLF, latin-1, NUL bytes, oversized, symlinks, vendored folders) are created in `tmp_path` by tests, never committed: `.gitignore` and `eol=lf` would change them.
- Dev CLI: `uv run python -m app.repomap <path> [--budget N] [--json]`.

## Database (app/core/db.py, app/runs)
- SQLAlchemy Core + asyncpg. Tables live in the feature's `repository.py`; query functions take an `AsyncConnection` and return Pydantic models.
- One engine per process, built in lifespan, `dispose()` on shutdown, injected with `EngineDep`. The app starts without a database; DB routes then return 503 `database_url_not_set`.
- Transactions: one per controller operation.

```python
resolved = await resolve_repo(client, body.repo_url, body.ref, settings)
async with transaction(engine, settings) as conn:
    await lock_run_key(conn, run_lock_key(full_name, sha))
    run = await insert_run(conn, ...)
    await append_event(conn, run.id, EventType.RUN_CREATED, {...})
```

- Never await network calls inside `transaction()`; the connection stays checked out until the block ends.
- Write a state change and its event in the same transaction. Change states only with compare-and-set: the worker's fenced functions (`claim_next_run`, `complete_run`, `fail_run`, `requeue_run`) or `transition_run` for moves outside a lease.
- Schema changes: write a new migration in `migrations/versions/` by hand, hardcode enum values in it, update the Core table, run `uv run alembic upgrade head`; the drift test fails if the two disagree.
- Tests that need Postgres use the `db_engine` (or `migrated_database_url`) fixture and are marked `db` automatically. Run `docker compose up -d postgres` and set `BUGPROOF_TEST_DATABASE_URL` to the `bugproof_test` database.

## Worker and queue (app/worker)
- Run it with `uv run python -m app.worker`; it needs `BUGPROOF_DATABASE_URL` and a migrated database.
- A run is the job. Claim with `claim_one` (claim + `status_changed` event in one transaction); never move a run to `running` any other way.
- Every write a job makes passes its `lease_token` (fencing). A `None` result or `LEASE_LOST` means stop and write nothing.
- Steps must be safe to repeat (at-least-once): new folder per attempt, idempotent stores.
- Time: lease expiry uses the database clock (`now()`); local deadlines use `time.monotonic()`, never wall-clock time.
- Blocking work in a job runs through `asyncio.to_thread`; external processes go through `run_git`-style helpers that kill the whole process tree when the task is cancelled. Never leave a thread or process running after a job ends.
- The pipeline is clone, map, baseline. `run_pipeline` requires `sandbox=` (no default) and `run_worker` requires the pipeline, so nothing skips the baseline by accident; the real one is `partial(run_pipeline, sandbox=make_sandbox(info))` with `info` from the startup `check_sandbox_ready`.
- A repo outcome (tests fail, install fails, timeout, OOM, too large) still ends the run `done` with a stored baseline. Only infrastructure errors fail or retry it: `SANDBOX_UNAVAILABLE` is retried, `SANDBOX_FAILED` fails.
- Results that belong to a finished attempt (map key, baseline) are written in `finish_job`, after the fenced `complete_run` matched, in the same transaction.
- Tests drive `run_worker` with a fake pipeline (`partial(run_pipeline, sandbox=fake, clone=..., mapper=...)`) and short leases; a crash is simulated by a claim nobody renews. Docker + DB tests (`tests/worker/test_worker_sandbox.py`) use the real sandbox and `container_sweeper=sweep_sandbox_containers`.

## Progress streaming (SSE)
- `GET /runs/{id}/events`; events are numbered per run (`seq`) and that number is the SSE `id`, so `Last-Event-ID` replay is exact.
- A stream never holds a database connection between polls. Errors before the first byte use the normal error body; after it, an `event: error` frame.
- Manual check: `curl.exe -N http://127.0.0.1:8000/runs/<id>/events`.

## Sandbox (app/sandbox)
- Every analyzed repo is hostile. Repo code runs only inside the sandbox container, never on the API or worker host; on the host we only read files to plan (`choose_python`, `plan_install`) and pack the tar.
- Docker is driven through the CLI with `docker(...)` / `docker_control(...)`, which use `run_process` from `app/core/process.py`: clean env (no `BUGPROOF_*`), wall-clock timeout, head/tail-capped output. Never `subprocess.run(..., capture_output=True)` on repo-controlled output, never unbounded reads.
- Killing the docker CLI does not stop the process in the container. Long execs pass `on_timeout=partial(remove_container_blocking, ...)`, and `run_baseline` removes the container in a shielded `finally`.
- Build docker arguments only in pure functions (`build_create_args`, `build_exec_args`, `build_pytest_argv`) as lists, never shell strings. Do not add flags that weaken isolation; `test_args.py` fails on mounts, `--privileged`, `--cap-add`, `--env` from the host and similar.
- Everything coming out of the container (exit codes, output, JUnit XML, files) is untrusted: cap it, parse it defensively (defusedxml), validate it with Pydantic, and let our own observations (timeout, OOM, exit code) win over the report.
- Repo outcomes (tests failed, install failed, timeout, OOM) are a `BaselineStatus`, not an error. Errors are for our infrastructure: `SANDBOX_UNAVAILABLE` (transient) and `SANDBOX_FAILED` (permanent).
- Setup: `docker build -t bugproof-sandbox:2 docker/sandbox` and `docker compose up -d egress-proxy`. Changing the image: edit `docker/sandbox/`, bump `sandbox_image_version` and the image label together, rebuild. Changing test tool versions: edit `tools.in`, recompile `tools.lock` with `uv pip compile --universal --python-version 3.12 --generate-hashes`. Changing scanner versions: edit `scanners.in`, recompile `scanners.lock` with `uv pip compile docker/sandbox/scanners.in --universal --python-version 3.13 --generate-hashes -o docker/sandbox/scanners.lock`. Scanners live in their own venv `/opt/scanners`, never in the system site-packages the test venv sees.
- Dev CLI: `uv run python -m app.sandbox <repo folder> [--json]`; `--sweep` removes leftover sandbox containers by age only. The worker's sweeper also uses run state (`plan_container_removals`).
- Baselines are stored in `run_baselines` (`app/sandbox/repository.py`) as summary columns plus the full report as JSONB, trimmed by `trim_for_storage` (failures first). Read them through `get_baseline`, which validates the JSON back into `SandboxReport`.
- Static scan (`app/scanners`): ruff and bandit run in a second container per attempt (`<baseline name>-scan`, same labels and hardening, `--network none`, only `*.py` files, nothing installed, no repo code run). Repo config is never read: ruff `--isolated`, bandit via `python -I` with our own `--ini`. Each tool runs under an in-container `timeout -s KILL`; stdout is read with `head_bytes = scan_max_output_bytes + 1`; JSON is parsed entry by entry with strict Pydantic models, paths must stay under `/work/repo`, messages are cleaned and capped, bandit `code` snippets and `metrics` are never kept. A broken tool is a `ToolStatus`, not an error. Findings are deduplicated by fingerprint (tool, rule, path, line), ordered most severe first, capped at `scan_max_findings`, and stored as `unverified` scanner findings in the fenced completion transaction.
- Tests: pure logic in unit tests (no Docker). Hostile behaviour in `tests/sandbox/test_hostile.py` with fixture repos in `tests/sandbox/fixtures/`; tests using `sandbox_info` are marked `docker` automatically. A new hostile fixture needs the `/opt/bugproof/SANDBOX` guard at the top of each test module, and its test must assert that no container with its run label is left. Test file names must be unique across `tests/`.

## Agent (app/agent)
- The graph is explicit: node functions in `app/agent/controller.py`, edges only in `TRANSITIONS`, `run_graph` runs them. Add a node by writing `<name>_node(ctx, state) -> state`, adding it to `NODES` and adding its rows to `TRANSITIONS`; `test_graph.py` checks every row.
- Every LLM call goes through `ask`, which checks the stop conditions first, fits the prompt (`fit_messages`) and maps budget and invalid-output errors to a stop or a problem. Only `LLM_UNAVAILABLE` (and other infrastructure errors) propagate, so the worker retries the run.
- Repo text, tool output and the hunter's hypotheses are wrapped with `wrap_untrusted` before any prompt. LLM output is validated JSON or a test file; the host only parses test files with `ast` and never imports or runs them.
- Confirmation is decided by pure functions (`static_problems`, `failure_kind`, `extract_actual`, `judge_case`, `judge_repro`, `same_proof`); keep them pure and table-tested. Never confirm by matching text of the assert line: the `BUGPROOF_ACTUAL=` marker value must equal the predicted value.
- Repro tests run through `exec_in_session` only: one exec at a time per session, full reset before and after, ctime tamper check, rebuild on taint. Never add an exec path that skips the reset.
- Each store call (`agent_store`) is one fenced transaction with its event; write a checkpoint before work that a retry should not repeat.
- Tests: pure logic in `tests/agent/test_checks.py`, `test_judge.py`, `test_graph.py`, `test_tools.py`; the whole graph with a scripted LLM (`tests/agent/fakes.py`, replies per `host/model`) and a scripted runner in `test_agent_flow.py`; fenced storage and endpoints in `test_agent_db.py`; the real session in `test_agent_docker.py`; real Groq in `test_agent_network.py` (`network`, needs `BUGPROOF_TEST_GROQ_API_KEY`).

## Agentic patterns used
| Concept | Where |
|---|---|
| State graph | `AgentState` + `TRANSITIONS` + named node functions (`app/agent/controller.py`) |
| Plain-code nodes vs agent nodes | ingest / map / baseline / scan / report / publish are code; hunt / triage / verify / fix are agents |
| Tool whitelist | read_file, search_code, get_repo_map, get_findings, get_baseline as native tools (JSON actions for models without tool support), arguments validated with Pydantic, read-only, scoped to the repo |
| Structured output | Pydantic validation of every LLM answer, one repair turn on invalid output |
| Evidence-first verification | cited file:line checked on the host, predicted actual value must appear in the failing test's output |
| Bounded fan-out | `TaskGroup` + `Semaphore` over selected hypotheses; test runs serialized per session |
| Model routing | small model for triage, main model for hunt and verify, fallback chain per tier |
| Reflection loop | verifier retries once with the failure output; fixer retries with the patch problems, repro failure or suite regression, max 3 |
| Human-in-the-loop | run status before publish (Phase 8) |
| Durable runs | fenced Postgres checkpoints + lease-based retries resume the graph |
| Guardrails | untrusted content tagging, secret guard, token / call / time budgets, sandbox reset + tamper check |
| Evals | seeded-bug benchmark with precision and recall (Phase 9) |
