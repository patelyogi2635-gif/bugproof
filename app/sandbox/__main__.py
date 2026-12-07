import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from app.core.config import Settings
from app.core.errors import AppError
from app.core.logging import setup_logging
from app.sandbox.controller import check_sandbox_ready, run_baseline, sweep_containers
from app.sandbox.model import SandboxReport

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
ATTEMPT_TOKEN_CHARS = 8
SUMMARY_TESTS = 20


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Read the command line.

    Args:
        argv: Arguments after the program name.

    Returns:
        Parsed arguments.
    """
    parser = argparse.ArgumentParser(
        prog="python -m app.sandbox", description="Run a repository's tests in the sandbox."
    )
    parser.add_argument("repo", type=Path, nargs="?", help="Folder of a checked-out repository.")
    parser.add_argument("--json", action="store_true", help="Print the full report as JSON.")
    parser.add_argument("--sweep", action="store_true", help="Only remove leftover sandbox containers.")
    return parser.parse_args(argv)


def summarize(report: SandboxReport) -> str:
    """Render a short human-readable summary.

    Args:
        report: Baseline report.

    Returns:
        Multi-line text.
    """
    lines = [
        f"status:   {report.status.value}",
        f"python:   {report.python}",
        f"install:  exit={report.install_exit_code} {report.install_duration_s:.1f}s sources={report.install_sources}",
        f"tests:    exit={report.test_exit_code} {report.test_duration_s:.1f}s total={report.total} "
        f"passed={report.passed} failed={report.failed} errors={report.errors} skipped={report.skipped}",
        f"output:   {report.output_bytes} bytes, truncated={report.output_truncated}",
        f"image:    {report.image_id}",
    ]
    lines += [f"  {case.outcome.value:<8} {case.nodeid}" for case in report.tests[:SUMMARY_TESTS]]
    if report.status.value.startswith("install") and report.install_output:
        lines += ["install output (tail):", report.install_output[-2000:]]
    return "\n".join(lines)


async def run_cli(args: argparse.Namespace, settings: Settings) -> int:
    """Run one baseline (or a sweep) and print the result.

    Args:
        args: Parsed arguments.
        settings: Application settings.

    Returns:
        Process exit code.
    """
    if args.sweep:
        print(f"removed {await sweep_containers(settings)} container(s)")
        return EXIT_OK
    info = await check_sandbox_ready(settings)
    with tempfile.TemporaryDirectory(prefix="bugproof-sandbox-") as work_dir:
        report = await run_baseline(
            args.repo.resolve(), Path(work_dir), uuid4(), uuid4().hex[:ATTEMPT_TOKEN_CHARS], info, settings
        )
    print(json.dumps(report.model_dump(mode="json"), indent=2) if args.json else summarize(report))
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    """Dev entry point: ``uv run python -m app.sandbox <repo> [--json]`` or ``--sweep``.

    Args:
        argv: Arguments; ``sys.argv[1:]`` when None.

    Returns:
        Process exit code: 0 on success, 1 on a sandbox error, 2 on bad usage.
    """
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if not args.sweep and (args.repo is None or not args.repo.is_dir()):
        print("error: give the folder of a checked-out repository", file=sys.stderr)
        return EXIT_USAGE
    settings = Settings()
    setup_logging(settings.log_level)
    try:
        return asyncio.run(run_cli(args, settings))
    except AppError as exc:
        print(f"error: {exc.code.value}: {exc.message} {exc.details}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
