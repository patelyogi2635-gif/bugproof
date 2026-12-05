import argparse
import sys
from pathlib import Path

from app.core.config import Settings
from app.core.errors import AppError
from app.repomap.controller import build_repo_map, dump_repo_map, render_repo_map


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Read the command line of the repo map dev tool.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        Parsed arguments: ``path``, ``budget`` and ``json``.
    """
    parser = argparse.ArgumentParser(
        prog="python -m app.repomap", description="Print the repo map of a local checkout (dev tool)."
    )
    parser.add_argument("path", type=Path, help="root folder of a checked-out repository")
    parser.add_argument("--budget", type=int, default=None, help="token budget for the rendered map")
    parser.add_argument("--json", action="store_true", help="print the full map as JSON instead of the rendered text")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Build a repo map for a local folder and print it.

    The rendered text goes to stdout and the token summary to stderr, so redirecting stdout to a
    file captures only the map.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        Process exit code: 0 on success, 1 when the folder cannot be mapped, 2 for a bad budget.
    """
    args = parse_args(argv)
    settings = Settings()
    budget = settings.repomap_token_budget if args.budget is None else args.budget
    if budget < 0:
        print("error: --budget must be 0 or more", file=sys.stderr)
        return 2
    try:
        repo_map = build_repo_map(args.path, settings)
    except AppError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 1
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if args.json:
        sys.stdout.write(dump_repo_map(repo_map))
        return 0
    rendered = render_repo_map(repo_map, budget, settings)
    sys.stdout.write(rendered.text)
    print(
        f"estimated tokens: {rendered.estimated_tokens} / {budget}; files shown: {rendered.included_files}; "
        f"omitted: {rendered.omitted_files}; skipped: {repo_map.stats.skipped_files}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
