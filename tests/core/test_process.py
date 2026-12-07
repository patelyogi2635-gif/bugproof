import asyncio
import io
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from app.core.process import CappedBytes, ProcessResult, capped_text, clean_env, read_capped, run_process

PY = sys.executable
BIG_OUTPUT_MB = 50
HEAD = 1024
TAIL = 512


async def run(argv: list[str], timeout_s: float = 20.0, **kwargs: Any) -> ProcessResult:
    return await run_process(
        argv,
        env=clean_env(),
        timeout_s=timeout_s,
        head_bytes=HEAD,
        tail_bytes=TAIL,
        kill_timeout_s=5.0,
        **kwargs,
    )


def test_read_capped_keeps_head_and_tail_and_counts_everything() -> None:
    data = b"A" * 3000 + b"B" * 3000 + b"C" * 3000

    result = read_capped(io.BytesIO(data), 1000, 500)

    assert result.head == b"A" * 1000
    assert result.tail == b"C" * 500
    assert result.total_bytes == len(data)
    assert result.truncated


def test_read_capped_small_output_is_whole() -> None:
    result = read_capped(io.BytesIO(b"hello world"), 5, 100)

    assert result.head + result.tail == b"hello world"
    assert not result.truncated


def test_read_capped_with_zero_tail() -> None:
    result = read_capped(io.BytesIO(b"x" * 100), 10, 0)

    assert result.head == b"x" * 10
    assert result.tail == b""
    assert result.total_bytes == 100


def test_capped_text_marks_omitted_bytes() -> None:
    output = CappedBytes(head=b"start", tail=b"end", total_bytes=108)

    assert capped_text(output) == "start\n[... 100 bytes omitted ...]\nend"


def test_clean_env_hides_bugproof_settings_and_adds_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUGPROOF_GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("bugproof_lowercase", "x")

    env = clean_env({"EXTRA": "1"})

    assert "BUGPROOF_GITHUB_TOKEN" not in env
    assert "bugproof_lowercase" not in env
    assert env["EXTRA"] == "1"


async def test_huge_output_is_capped_but_fully_drained() -> None:
    script = f"import sys; sys.stdout.buffer.write(b'x' * ({BIG_OUTPUT_MB} * 1024 * 1024)); sys.stdout.flush()"

    result = await run([PY, "-c", script])

    assert result.exit_code == 0
    assert len(result.stdout.head) == HEAD
    assert len(result.stdout.tail) == TAIL
    assert result.stdout.total_bytes == BIG_OUTPUT_MB * 1024 * 1024
    assert result.stdout.truncated


async def test_exit_code_and_stderr_are_returned() -> None:
    result = await run([PY, "-c", "import sys; sys.stderr.write('boom'); sys.exit(3)"])

    assert result.exit_code == 3
    assert capped_text(result.stderr) == "boom"
    assert not result.timed_out


async def test_stdin_file_is_fed_to_the_child(tmp_path: Path) -> None:
    source = tmp_path / "in.txt"
    source.write_bytes(b"piped input")

    result = await run([PY, "-c", "import sys; sys.stdout.write(sys.stdin.read())"], stdin_path=source)

    assert capped_text(result.stdout) == "piped input"


async def test_timeout_runs_hook_and_kills_the_child() -> None:
    calls: list[str] = []
    started = time.monotonic()

    result = await run([PY, "-c", "import time; time.sleep(30)"], timeout_s=0.5, on_timeout=lambda: calls.append("x"))

    assert result.timed_out
    assert calls == ["x"]
    assert time.monotonic() - started < 10


async def test_cancel_runs_hook_and_kills_the_child(tmp_path: Path) -> None:
    calls: list[str] = []
    marker = tmp_path / "late.txt"
    script = f"import time; time.sleep(3); open({str(marker)!r}, 'w').write('late')"
    task = asyncio.create_task(run([PY, "-c", script], on_timeout=lambda: calls.append("x")))
    await asyncio.sleep(0.5)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(4)

    assert calls == ["x"]
    assert not marker.exists()


async def test_missing_program_raises_file_not_found() -> None:
    with pytest.raises(FileNotFoundError):
        await run(["bugproof-no-such-program-xyz"])
