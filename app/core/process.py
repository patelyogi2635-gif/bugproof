import asyncio
import ctypes
import logging
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from ctypes import wintypes
from functools import cache
from pathlib import Path
from typing import IO, Any

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

HIDDEN_ENV_PREFIX = "BUGPROOF_"
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
READ_CHUNK_BYTES = 64 * 1024
OMITTED_MARKER = "\n[... {count} bytes omitted ...]\n"

TimeoutHook = Callable[[], None]


class CappedBytes(BaseModel):
    model_config = ConfigDict(frozen=True)

    head: bytes = b""
    tail: bytes = b""
    total_bytes: int = Field(default=0, ge=0)

    @property
    def truncated(self) -> bool:
        """Tell whether bytes between head and tail were dropped."""
        return self.total_bytes > len(self.head) + len(self.tail)


class ProcessResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    exit_code: int
    stdout: CappedBytes
    stderr: CappedBytes
    timed_out: bool = False
    duration_s: float = Field(ge=0)


def clean_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build a child process environment: the current one without BugProof settings, plus ``extra``.

    Args:
        extra: Variables to add or override.

    Returns:
        Environment mapping for ``subprocess.Popen``.
    """
    inherited = {key: value for key, value in os.environ.items() if not key.upper().startswith(HIDDEN_ENV_PREFIX)}
    return {**inherited, **(extra or {})}


def capped_text(output: CappedBytes) -> str:
    """Decode captured output, marking where bytes were dropped.

    Args:
        output: Captured output.

    Returns:
        Head and tail as text, joined by an "omitted" marker when the output was truncated.
    """
    head = output.head.decode(errors="replace")
    if not output.truncated:
        return head + output.tail.decode(errors="replace")
    omitted = output.total_bytes - len(output.head) - len(output.tail)
    return head + OMITTED_MARKER.format(count=omitted) + output.tail.decode(errors="replace")


def process_group_options() -> dict[str, Any]:
    """Start a child in its own process group, so it and every helper it spawns can be killed together.

    Returns:
        ``creationflags=CREATE_NEW_PROCESS_GROUP`` on Windows, ``start_new_session=True`` elsewhere.
    """
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


@cache
def windows_kernel32() -> Any:
    """Load kernel32 with exact handle types, so 64-bit handles are not truncated to 32-bit ints.

    Returns:
        The kernel32 library with the Job Object functions typed.
    """
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def create_kill_group(pid: int) -> int | None:
    """On Windows, put a new process into its own Job Object.

    Every process it starts later joins the same job, whatever its parent PID says (MSYS tools such as ``sh``
    and ``sleep`` break the parent chain that ``taskkill /T`` follows), so ``TerminateJobObject`` kills them all.

    Args:
        pid: Process ID of the new process.

    Returns:
        The job handle, or None on other systems or when the job could not be set up (``taskkill`` is used then).
    """
    if os.name != "nt":
        return None
    kernel32 = windows_kernel32()
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    process = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
    assigned = bool(process) and bool(kernel32.AssignProcessToJobObject(job, process))
    if process:
        kernel32.CloseHandle(process)
    if not assigned:
        kernel32.CloseHandle(job)
        logger.warning("job_object_unavailable", extra={"pid": pid, "error": ctypes.get_last_error()})
        return None
    return job


def close_kill_group(job: int | None) -> None:
    """Release a Job Object handle; processes still in the job keep running.

    Args:
        job: Handle from ``create_kill_group``, or None.
    """
    if job is not None:
        windows_kernel32().CloseHandle(job)


def start_process(
    argv: list[str], cwd: Path | None, env: Mapping[str, str], stdin_path: Path | None = None
) -> tuple[subprocess.Popen[bytes], int | None]:
    """Launch a command without a shell, in a group that can be killed whole.

    Args:
        argv: Program and arguments.
        cwd: Working directory, or None for the current one.
        env: Full environment of the child.
        stdin_path: File fed to the child's standard input; empty input when None.

    Returns:
        The running process and its Windows Job Object handle (None elsewhere).

    Raises:
        FileNotFoundError: When the program does not exist.
        OSError: When ``stdin_path`` cannot be opened or the process cannot start.
    """
    stdin: IO[bytes] | int = subprocess.DEVNULL if stdin_path is None else stdin_path.open("rb")
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=dict(env),
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **process_group_options(),
        )
    finally:
        if not isinstance(stdin, int):
            stdin.close()
    return process, create_kill_group(process.pid)


def kill_process_tree(process: subprocess.Popen[bytes], job: int | None, kill_timeout_s: float) -> None:
    """Kill a process and every process it started.

    Windows terminates the Job Object (falling back to ``taskkill /T /F``); other systems kill the whole process
    group.

    Args:
        process: Process started by ``start_process``.
        job: Its Job Object handle, or None.
        kill_timeout_s: Longest wait for ``taskkill``.
    """
    try:
        if job is not None and windows_kernel32().TerminateJobObject(job, 1):
            pass
        elif os.name == "nt":
            if process.poll() is None:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=kill_timeout_s,
                    check=False,
                )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("process_tree_kill_failed", extra={"pid": process.pid, "exc_type": type(exc).__name__})
    if process.poll() is None:
        process.kill()


def read_capped(stream: IO[bytes], head_bytes: int, tail_bytes: int) -> CappedBytes:
    """Read a stream to its end, keeping only its first and last bytes (blocking; call in a thread).

    Everything is drained, so the writer never blocks on a full pipe, but memory stays bounded by
    ``head_bytes + tail_bytes`` whatever the child prints.

    Args:
        stream: Pipe to read; closed at the end.
        head_bytes: Bytes kept from the start.
        tail_bytes: Bytes kept from the end.

    Returns:
        The kept bytes and the total read.
    """
    head = bytearray()
    tail = bytearray()
    total = 0
    try:
        while chunk := stream.read(READ_CHUNK_BYTES):
            total += len(chunk)
            room = head_bytes - len(head)
            if room > 0:
                head.extend(chunk[:room])
                chunk = chunk[room:]
            if chunk and tail_bytes > 0:
                tail.extend(chunk)
                del tail[:-tail_bytes]
    except (OSError, ValueError) as exc:
        logger.warning("process_output_read_failed", extra={"exc_type": type(exc).__name__})
    finally:
        stream.close()
    return CappedBytes(head=bytes(head), tail=bytes(tail), total_bytes=total)


def start_reader(stream: IO[bytes], head_bytes: int, tail_bytes: int) -> tuple[threading.Thread, list[CappedBytes]]:
    """Read one pipe in a daemon thread.

    Args:
        stream: Pipe to drain.
        head_bytes: Bytes kept from the start.
        tail_bytes: Bytes kept from the end.

    Returns:
        The thread and a list that receives the result when the thread ends.
    """
    box: list[CappedBytes] = []
    thread = threading.Thread(target=lambda: box.append(read_capped(stream, head_bytes, tail_bytes)), daemon=True)
    thread.start()
    return thread, box


def wait_process(
    process: subprocess.Popen[bytes],
    job: int | None,
    timeout_s: float,
    head_bytes: int,
    tail_bytes: int,
    kill_timeout_s: float,
    on_timeout: TimeoutHook | None = None,
) -> ProcessResult:
    """Wait for a process with bounded output, killing its tree when it runs past ``timeout_s`` (blocking).

    Args:
        process: Process started by ``start_process``.
        job: Its Job Object handle, or None.
        timeout_s: Wall-clock limit.
        head_bytes: Bytes kept from the start of each stream.
        tail_bytes: Bytes kept from the end of each stream.
        kill_timeout_s: Longest wait for the kill and for the readers after it.
        on_timeout: Called before the kill, for work the kill alone cannot do (``docker rm -f``).

    Returns:
        Exit code, captured output and whether the timeout fired.
    """
    started = time.monotonic()
    stdout_thread, stdout_box = start_reader(process.stdout, head_bytes, tail_bytes)
    stderr_thread, stderr_box = start_reader(process.stderr, head_bytes, tail_bytes)
    timed_out = False
    try:
        process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        if on_timeout is not None:
            on_timeout()
        kill_process_tree(process, job, kill_timeout_s)
        process.wait()
    stdout_thread.join(kill_timeout_s if timed_out else None)
    stderr_thread.join(kill_timeout_s if timed_out else None)
    return ProcessResult(
        exit_code=process.returncode,
        stdout=stdout_box[0] if stdout_box else CappedBytes(),
        stderr=stderr_box[0] if stderr_box else CappedBytes(),
        timed_out=timed_out,
        duration_s=time.monotonic() - started,
    )


async def run_process(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str],
    timeout_s: float,
    head_bytes: int,
    tail_bytes: int,
    kill_timeout_s: float,
    stdin_path: Path | None = None,
    on_timeout: TimeoutHook | None = None,
) -> ProcessResult:
    """Run one command; if the calling task is cancelled, kill it and everything it started.

    Launching happens on the event loop (a launch inside a thread could finish after a cancellation and leak the
    process); waiting happens in a thread (decision 8: no asyncio subprocesses). On cancellation ``on_timeout``
    runs, the tree is killed, and the waiting thread is awaited before the cancellation propagates, so nothing is
    left running.

    Args:
        argv: Program and arguments.
        cwd: Working directory.
        env: Full environment of the child.
        timeout_s: Wall-clock limit.
        head_bytes: Bytes kept from the start of each stream.
        tail_bytes: Bytes kept from the end of each stream.
        kill_timeout_s: Longest wait for the kill.
        stdin_path: File fed to standard input.
        on_timeout: Called on timeout or cancellation before the kill.

    Returns:
        The process result.

    Raises:
        FileNotFoundError: When the program does not exist.
        OSError: When the process cannot start.
    """
    process, job = start_process(argv, cwd, env, stdin_path)
    waiter = asyncio.ensure_future(
        asyncio.to_thread(wait_process, process, job, timeout_s, head_bytes, tail_bytes, kill_timeout_s, on_timeout)
    )
    try:
        return await asyncio.shield(waiter)
    except asyncio.CancelledError:
        await asyncio.shield(asyncio.to_thread(stop_cancelled, process, job, kill_timeout_s, on_timeout))
        await asyncio.shield(asyncio.gather(waiter, return_exceptions=True))
        logger.info("process_cancelled", extra={"program": Path(argv[0]).name, "pid": process.pid})
        raise
    finally:
        if waiter.done():
            close_kill_group(job)


def stop_cancelled(
    process: subprocess.Popen[bytes], job: int | None, kill_timeout_s: float, on_timeout: TimeoutHook | None
) -> None:
    """Stop a process whose caller was cancelled: run the hook, then kill the tree.

    Args:
        process: Process to stop.
        job: Its Job Object handle, or None.
        kill_timeout_s: Longest wait for the kill.
        on_timeout: Hook to run first, if any.
    """
    if on_timeout is not None:
        on_timeout()
    kill_process_tree(process, job, kill_timeout_s)
