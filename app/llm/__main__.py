import argparse
import asyncio
import json
import sys
from pathlib import Path

from app.core.config import Settings
from app.core.errors import AppError
from app.core.logging import setup_logging
from app.llm.controller import (
    build_llm_runtime,
    close_llm_runtime,
    complete,
    complete_structured,
    new_run_budget,
    probe_openrouter,
    provider_configs,
    system_prompt,
    wrap_untrusted,
)
from app.llm.model import CallStatus, ChatMessage, DemoAnswer, LLMRequest, LLMResult, ProbeResult, ProviderName, Role

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
CLI_STEP = "cli"
CLI_TASK = "Answer the user's question briefly and accurately."
MAX_UNTRUSTED_BYTES = 64 * 1024


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Read the command line.

    Args:
        argv: Arguments after the program name.

    Returns:
        Parsed arguments.
    """
    parser = argparse.ArgumentParser(
        prog="python -m app.llm", description="Send one test prompt through the LLM layer."
    )
    parser.add_argument("prompt", nargs="?", help="Question to send.")
    parser.add_argument("--provider", choices=[name.value for name in ProviderName], help="Use only this provider.")
    parser.add_argument("--schema", action="store_true", help="Ask for structured output (answer + confidence).")
    parser.add_argument("--untrusted", type=Path, help="Attach a file as untrusted repository content.")
    parser.add_argument("--max-tokens", type=int, default=None, help="Output token limit.")
    parser.add_argument("--json", action="store_true", help="Print the result as JSON.")
    parser.add_argument(
        "--probe-openrouter",
        action="store_true",
        help="List OpenRouter :free models and test a few with data_collection: deny; no prompt needed.",
    )
    parser.add_argument("--probe-limit", type=int, default=None, help="Most models to probe.")
    return parser.parse_args(argv)


def build_request(args: argparse.Namespace) -> LLMRequest:
    """Build the request the CLI sends.

    Args:
        args: Parsed arguments.

    Returns:
        LLM request with the untrusted-content system prompt.
    """
    user_text = args.prompt
    if args.untrusted is not None:
        content = args.untrusted.read_bytes()[:MAX_UNTRUSTED_BYTES].decode("utf-8", errors="replace")
        user_text = f"{user_text}\n\n{wrap_untrusted(content, args.untrusted.name)}"
    return LLMRequest(
        step=CLI_STEP,
        messages=[
            ChatMessage(role=Role.SYSTEM, content=system_prompt(CLI_TASK)),
            ChatMessage(role=Role.USER, content=user_text),
        ],
        max_tokens=args.max_tokens,
    )


def summarize(result: LLMResult, answer: str) -> str:
    """Render the answer and the call facts.

    Args:
        result: Call result.
        answer: Text to show.

    Returns:
        Multi-line text.
    """
    return "\n".join(
        [
            answer,
            "",
            f"provider: {result.provider.value}  model: {result.model}",
            f"tokens:   prompt={result.usage.prompt_tokens} completion={result.usage.completion_tokens}",
            f"latency:  {result.latency_ms} ms  attempts: {result.attempts}  finish: {result.finish_reason}",
        ]
    )


def render_probe(results: list[ProbeResult]) -> str:
    """Render probe results as a table, working models first.

    Args:
        results: Probe results.

    Returns:
        Multi-line text.
    """
    ordered = sorted(results, key=lambda result: result.status != CallStatus.OK)
    lines = [f"{'model':<55} {'mode':<12} {'status':<14} {'http':<5} {'ms':>6}  reason"]
    for result in ordered:
        reason = result.message or result.error_code or ""
        lines.append(
            f"{result.model:<55} {result.json_mode:<12} {result.status.value:<14} {result.http_status or '-'!s:<5} "
            f"{result.latency_ms:>6}  {reason}"
        )
    working = [f"{result.model} ({result.json_mode})" for result in ordered if result.status == CallStatus.OK]
    lines.append("")
    lines.append(f"working under data_collection=deny: {', '.join(working) if working else 'none'}")
    return "\n".join(lines)


async def run_probe(args: argparse.Namespace, settings: Settings) -> int:
    """Probe free OpenRouter models and print which ones answer.

    Args:
        args: Parsed arguments.
        settings: Application settings.

    Returns:
        0 when at least one model answered, otherwise 1.
    """
    runtime = build_llm_runtime(settings, show_provider_errors=True)
    try:
        results = await probe_openrouter(runtime, args.probe_limit or settings.llm_probe_max_models)
    finally:
        await close_llm_runtime(runtime)
    if args.json:
        print(json.dumps([result.model_dump(mode="json") for result in results], indent=2))
    else:
        print(render_probe(results))
    return EXIT_OK if any(result.status == CallStatus.OK for result in results) else EXIT_ERROR


async def run_cli(args: argparse.Namespace, settings: Settings) -> int:
    """Send the prompt and print the answer.

    Args:
        args: Parsed arguments.
        settings: Application settings.

    Returns:
        Process exit code.
    """
    runtime = build_llm_runtime(settings, show_provider_errors=True)
    budget = new_run_budget(settings)
    try:
        request = build_request(args)
        if args.schema:
            parsed, result = await complete_structured(runtime, request, DemoAnswer, budget)
            answer = parsed.model_dump_json(indent=2)
        else:
            result = await complete(runtime, request, budget)
            answer = result.content or ""
    finally:
        await close_llm_runtime(runtime)
    if args.json:
        print(json.dumps({"answer": answer, "result": result.model_dump(mode="json", exclude={"content"})}, indent=2))
    else:
        print(summarize(result, answer))
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    """Dev entry point: ``uv run python -m app.llm "prompt" [--provider groq] [--schema] [--json]``, or
    ``--probe-openrouter``.

    Providers' 4xx error messages are shown (cleaned, capped, secrets redacted) so a refusal explains itself; they
    are printed only, never logged or stored.

    Args:
        argv: Arguments; ``sys.argv[1:]`` when None.

    Returns:
        Process exit code: 0 on success, 1 on an LLM error (or no working model in a probe), 2 on bad usage or no
        configured provider.
    """
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.prompt is None and not args.probe_openrouter:
        print("error: give a prompt, or use --probe-openrouter", file=sys.stderr)
        return EXIT_USAGE
    if args.probe_limit is not None and args.probe_limit < 1:
        print("error: --probe-limit must be at least 1", file=sys.stderr)
        return EXIT_USAGE
    if args.untrusted is not None and not args.untrusted.is_file():
        print("error: --untrusted must name a file", file=sys.stderr)
        return EXIT_USAGE
    settings = Settings()
    if args.probe_openrouter:
        args.provider = ProviderName.OPENROUTER.value
    if args.provider is not None:
        settings = settings.model_copy(
            update={"llm_provider_order": (args.provider,), "llm_openrouter_tiers": ("main", "small")}
        )
    setup_logging(settings, sys.stderr)
    if not provider_configs(settings):
        print("error: no API key for the chosen provider(s): set BUGPROOF_GROQ_API_KEY or ", end="", file=sys.stderr)
        print("BUGPROOF_OPENROUTER_API_KEY in .env", file=sys.stderr)
        return EXIT_USAGE
    try:
        return asyncio.run(run_probe(args, settings) if args.probe_openrouter else run_cli(args, settings))
    except AppError as exc:
        print(f"error: {exc.code.value}: {exc.message} {json.dumps(exc.details)}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
