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
