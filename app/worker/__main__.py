import asyncio
import logging
import signal
import sys
from types import FrameType

from app.core.config import Settings
from app.core.db import build_engine
from app.core.logging import setup_logging
from app.worker.controller import build_worker_id, run_worker

logger = logging.getLogger("app.worker")

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_INTERRUPTED = 130
DB_CONNECTIONS_PER_JOB = 2
DB_CONNECTIONS_FOR_LOOP = 1


def shutdown_signals() -> list[signal.Signals]:
    """List the signals that request a graceful stop on this OS.

    Returns:
        SIGINT and SIGTERM, plus SIGBREAK (Ctrl+Break) on Windows.
    """
    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)
    return signals


def install_signal_handlers(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    """Make the first Ctrl+C (or SIGTERM) a graceful stop and the second an immediate exit.

    ``loop.add_signal_handler`` is not implemented on Windows, so this uses ``signal.signal`` and hands the request
    to the event loop with ``call_soon_threadsafe``. It works the same on Linux.

    Args:
        loop: Running event loop.
        stop: Event the worker loop watches.
    """

    def on_signal(signum: int, frame: FrameType | None) -> None:
        if stop.is_set():
            raise KeyboardInterrupt
        logger.info("shutdown_requested", extra={"signal": signal.Signals(signum).name})
        loop.call_soon_threadsafe(stop.set)

    for sig in shutdown_signals():
        signal.signal(sig, on_signal)


async def serve(settings: Settings) -> None:
    """Run the worker until a shutdown signal, owning its engine for its whole life.

    Args:
        settings: Worker settings.
    """
    stop = asyncio.Event()
    install_signal_handlers(asyncio.get_running_loop(), stop)
    await asyncio.to_thread(settings.workspace_root.mkdir, parents=True, exist_ok=True)
    engine = build_engine(settings)
    worker_id = build_worker_id()
    logger.info(
        "worker_started",
        extra={
            "worker_id": worker_id,
            "version": settings.app_version,
            "max_jobs": settings.worker_max_jobs,
            "lease_s": settings.worker_lease_s,
            "job_timeout_s": settings.run_job_timeout_s,
            "max_attempts": settings.worker_max_attempts,
            "workspace_root": str(settings.workspace_root),
        },
    )
    try:
        await run_worker(engine, settings, stop, worker_id=worker_id)
    finally:
        await engine.dispose()
        logger.info("worker_stopped", extra={"worker_id": worker_id, "db_engine_disposed": True})


def main() -> int:
    """Start the worker: ``uv run python -m app.worker``.

    Returns:
        Process exit code: 0 after a graceful stop, 2 without a database URL, 130 after a forced stop.
    """
    settings = Settings()
    setup_logging(settings.log_level)
    if settings.database_url is None:
        logger.error("database_not_configured", extra={"hint": "set BUGPROOF_DATABASE_URL"})
        return EXIT_CONFIG
    pool_size = settings.worker_max_jobs * DB_CONNECTIONS_PER_JOB + DB_CONNECTIONS_FOR_LOOP
    settings = settings.model_copy(update={"db_pool_size": pool_size, "db_max_overflow": 0})
    try:
        asyncio.run(serve(settings))
    except KeyboardInterrupt:
        logger.warning("worker_forced_exit", extra={"hint": "leases expire and another worker recovers the runs"})
        return EXIT_INTERRUPTED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
