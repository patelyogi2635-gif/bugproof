import argparse
import asyncio
import logging
import sys
from pathlib import Path

from app.core.config import Settings
from app.core.db import build_engine
from app.core.errors import AppError
from app.core.logging import setup_logging
from app.llm.controller import build_llm_runtime, close_llm_runtime
from app.llm.repository import make_db_recorder
from app.sandbox.controller import check_sandbox_ready
from app.worker.__main__ import install_signal_handlers
from app.worker.controller import make_scanner
from evals.controller import git_sha, load_benchmark, render_markdown, run_eval

logger = logging.getLogger("evals")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BENCHMARK_ROOT = PROJECT_ROOT / "evals" / "repos"
RESULTS_DIR = PROJECT_ROOT / "evals" / "results"
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG = 2
EXIT_INTERRUPTED = 130
EVAL_DB_POOL_SIZE = 4


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Read the command line.

    Args:
        argv: Arguments; None for ``sys.argv``.

    Returns:
        Parsed arguments.
    """
    parser = argparse.ArgumentParser(
        prog="python -m evals.run",
        description="Run the real BugProof pipeline (sandbox + real LLM) on the seeded benchmark and score it.",
    )
    parser.add_argument("--repo", action="append", help="Only this benchmark repo (repeatable). Default: all.")
    parser.add_argument("--repeat", type=int, default=1, help="Fresh runs per repo (default 1).")
    parser.add_argument("--fresh", action="store_true", help="Rerun repetitions already stored as done.")
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    return args


def eval_settings(settings: Settings) -> Settings:
    """Force the eval's safety settings: never publish, one job at a time.

    Args:
        settings: Settings from the environment.

    Returns:
        The adjusted settings.
    """
    return settings.model_copy(
        update={"publish_enabled": False, "worker_max_jobs": 1, "db_pool_size": EVAL_DB_POOL_SIZE, "db_max_overflow": 0}
    )


async def serve(settings: Settings, args: argparse.Namespace) -> int:
    """Check the sandbox, own the engine and LLM runtime, and run the eval.

    Args:
        settings: Eval settings.
        args: Parsed arguments.

    Returns:
        Exit code.
    """
    try:
        info = await check_sandbox_ready(settings)
    except AppError as exc:
        logger.error("sandbox_not_ready", extra={"code": exc.code.value, "detail": exc.message})
        return EXIT_CONFIG
    stop = asyncio.Event()
    install_signal_handlers(asyncio.get_running_loop(), stop)
    await asyncio.to_thread(settings.workspace_root.mkdir, parents=True, exist_ok=True)
    engine = build_engine(settings)
    runtime = build_llm_runtime(settings, recorder=make_db_recorder(engine, settings))
    try:
        repos = await asyncio.to_thread(load_benchmark, BENCHMARK_ROOT, args.repo)
        sha = await asyncio.to_thread(git_sha, PROJECT_ROOT)
        report = await run_eval(
            engine,
            settings,
            repos,
            RESULTS_DIR,
            args.repeat,
            args.fresh,
            info=info,
            runtime=runtime,
            scanner=make_scanner(info),
            stop=stop,
            sha=sha,
        )
    except AppError as exc:
        logger.error("eval_failed", extra={"code": exc.code.value, "detail": exc.message, "details": exc.details})
        return EXIT_ERROR
    finally:
        await close_llm_runtime(runtime)
        await engine.dispose()
    if report is None:
        logger.warning("eval_interrupted", extra={"hint": "run the same command again to resume"})
        return EXIT_INTERRUPTED
    sys.stdout.write(render_markdown(report))
    logger.info("eval_finished", extra={"results": str(RESULTS_DIR / "results.md")})
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    """Entry point: ``uv run python -m evals.run [--repo NAME] [--repeat N] [--fresh]``.

    Args:
        argv: Arguments; None for ``sys.argv``.

    Returns:
        Exit code: 0 done, 1 eval error, 2 missing configuration or sandbox, 130 interrupted.
    """
    args = parse_args(argv)
    settings = Settings()
    setup_logging(settings)
    if settings.database_url is None:
        logger.error("database_not_configured", extra={"hint": "set BUGPROOF_DATABASE_URL"})
        return EXIT_CONFIG
    if settings.groq_api_key is None:
        logger.error("llm_not_configured", extra={"hint": "set BUGPROOF_GROQ_API_KEY"})
        return EXIT_CONFIG
    try:
        return asyncio.run(serve(eval_settings(settings), args))
    except KeyboardInterrupt:
        logger.warning("eval_forced_exit", extra={"hint": "run the same command again to resume"})
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
