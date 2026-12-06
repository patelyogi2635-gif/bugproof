# Engineering standards

## Async
- async for I/O only: GitHub API, LLM calls, Postgres, Redis.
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
    SANDBOX_TIMEOUT = "sandbox_timeout"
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
inspection = await inspect_repo(client, body.repo_url, body.ref, settings)
async with transaction(engine, settings) as conn:
    await lock_run_key(conn, run_lock_key(full_name, sha))
    run = await insert_run(conn, ...)
    await append_event(conn, run.id, EventType.RUN_CREATED, {...})
```

- Never await network calls inside `transaction()`; the connection stays checked out until the block ends.
- Write a state change and its event in the same transaction. Change states only with `transition_run` (compare-and-set).
- Schema changes: write a new migration in `migrations/versions/` by hand, hardcode enum values in it, update the Core table, run `uv run alembic upgrade head`; the drift test fails if the two disagree.
- Tests that need Postgres use the `db_engine` (or `migrated_database_url`) fixture and are marked `db` automatically. Run `docker compose up -d postgres` and set `BUGPROOF_TEST_DATABASE_URL` to the `bugproof_test` database.

## Agentic patterns used
| Concept | Where |
|---|---|
| State graph | LangGraph state: repo map, findings, hypotheses, verifications, patches |
| Plain-code nodes vs agent nodes | ingest / scan / publish are code; hunt / verify / fix are agents |
| Tool whitelist | read_file, search_code, run_tests, write_file, scoped to the repo |
| Structured output | Pydantic validation of every LLM answer, retry on invalid output |
| Parallel fan-out | Send API, one verifier per hypothesis |
| Reflection loop | fixer retries with test failure output, max 3 |
| Human-in-the-loop | interrupt() before publish |
| Durable runs | Postgres checkpointer |
| Guardrails | untrusted repo content, no credentials in LLM context, token and step budgets |
| Evals | seeded-bug benchmark with precision and recall |
