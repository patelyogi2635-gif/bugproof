import io
import json
import logging
import re
import sys
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime, tzinfo
from typing import Any, TextIO

from app.core.config import Settings

HANDLER_NAME = "bugproof_json"
RESERVED_RECORD_FIELDS = frozenset(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "color_message"}
UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
CORE_PAYLOAD_KEYS = frozenset({"time", "level", "logger", "message", "request_id", "run_id"})
TEXT_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"
TEXT_FIELDS_SEPARATOR = " \u2014 "
TEXT_TRACEBACK_PREFIX = "  | "
SHORT_ID_CHARS = 8
TRUNCATION_MARK = "..."
UNSAFE_TEXT = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
NEEDS_QUOTES = re.compile(r'[\s="]')

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
run_id_var: ContextVar[str | None] = ContextVar("run_id", default=None)


def get_request_id() -> str | None:
    """Return the request ID of the request being handled in the current context.

    Returns:
        The request ID, or None outside a request.
    """
    return request_id_var.get()


def get_run_id() -> str | None:
    """Return the run ID of the run being executed in the current context.

    Returns:
        The run ID, or None outside a run.
    """
    return run_id_var.get()


def build_log_payload(record: logging.LogRecord, request_id: str | None, run_id: str | None) -> dict[str, Any]:
    """Build the JSON object for one log record.

    Values passed through ``extra=`` become top-level keys, but they can never replace the core keys.

    Args:
        record: Log record to render.
        request_id: Current request ID, if any.
        run_id: Current run ID, if any.

    Returns:
        JSON-serializable dictionary.
    """
    payload: dict[str, Any] = {
        "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
        "level": record.levelname,
        "logger": record.name,
        "message": record.getMessage(),
        "request_id": request_id,
        "run_id": run_id,
    }
    for key, value in record.__dict__.items():
        if key not in RESERVED_RECORD_FIELDS and key not in payload:
            payload[key] = value
    if record.exc_info:
        payload["exception"] = logging.Formatter().formatException(record.exc_info)
    if record.stack_info:
        payload["stack"] = record.stack_info
    return payload


def render_json_record(record: logging.LogRecord) -> logging.LogRecord:
    """Handler filter that returns a copy of the record carrying its JSON line in ``record.json``.

    The traceback is moved into the JSON, so the formatter does not append it as plain text.

    Args:
        record: Original log record.

    Returns:
        New log record ready for the ``%(json)s`` formatter.
    """
    payload = build_log_payload(record, request_id_var.get(), run_id_var.get())
    rendered = logging.makeLogRecord(record.__dict__)
    rendered.json = json.dumps(payload, default=str)
    rendered.exc_info = None
    rendered.exc_text = None
    rendered.stack_info = None
    return rendered


def escape_text(text: str) -> str:
    """Replace newlines and other control characters with visible escapes, so one record stays one line.

    Args:
        text: Any text, possibly from outside (paths, provider messages, exception text).

    Returns:
        The text with ``\\n``, ``\\x1b``, ``\\u2028`` and similar instead of the raw characters.
    """
    return UNSAFE_TEXT.sub(lambda match: match.group().encode("unicode_escape").decode("ascii"), text)


def cap_text(text: str, max_chars: int) -> str:
    """Cut text to a character limit and mark the cut.

    Args:
        text: Text.
        max_chars: Most characters kept before the mark.

    Returns:
        The text, or its start followed by ``...``.
    """
    return text if len(text) <= max_chars else text[:max_chars] + TRUNCATION_MARK


def render_text_value(value: Any, max_chars: int) -> str:
    """Render one field value for the text format: escaped, capped, and quoted when it has spaces, ``=`` or ``"``.

    Args:
        value: Field value; strings are shown as they are, everything else as JSON (``true``, ``null``, lists).
        max_chars: Most characters per value.

    Returns:
        The rendered value.
    """
    text = value if isinstance(value, str) else json.dumps(value, default=str, sort_keys=True, ensure_ascii=False)
    text = cap_text(escape_text(text), max_chars)
    if text and not NEEDS_QUOTES.search(text):
        return text
    return '"' + text.replace('"', '\\"') + '"'


def format_text_line(
    record: logging.LogRecord,
    request_id: str | None,
    run_id: str | None,
    max_chars: int,
    tz: tzinfo | None = None,
) -> str:
    """Render one record as a human-readable line, with the same event name and fields as the JSON format.

    ``2026-12-13T10:45:57 [INFO] [app.worker] worker_started \u2014 worker_id=host:1234:ab12 max_jobs=2``: local time to
    the second, level, logger, the event name, then ``rid=`` and ``run=`` (first 8 characters, only when set) and the
    other fields sorted by name. A traceback follows on its own lines, each prefixed with ``  | ``.

    Args:
        record: Log record.
        request_id: Current request ID, if any.
        run_id: Current run ID, if any.
        max_chars: Most characters per value (and for the message).
        tz: Time zone; the machine's local zone when None (tests pass UTC).

    Returns:
        The line, plus traceback lines when the record carries an exception or stack.
    """
    payload = build_log_payload(record, request_id, run_id)
    traceback_keys = (("exception", record.exc_info), ("stack", record.stack_info))
    blocks = [payload.pop(key) for key, present in traceback_keys if present]
    moment = datetime.fromtimestamp(record.created, tz).strftime(TEXT_TIME_FORMAT)
    fields: list[str] = []
    if request_id:
        fields.append(f"rid={render_text_value(request_id[:SHORT_ID_CHARS], max_chars)}")
    if run_id:
        fields.append(f"run={render_text_value(run_id[:SHORT_ID_CHARS], max_chars)}")
    extras = sorted((key, value) for key, value in payload.items() if key not in CORE_PAYLOAD_KEYS)
    fields += [f"{escape_text(key)}={render_text_value(value, max_chars)}" for key, value in extras]
    message = cap_text(escape_text(payload["message"]), max_chars)
    line = f"{moment} [{payload['level']}] [{escape_text(record.name)}] {message}"
    if fields:
        line += TEXT_FIELDS_SEPARATOR + " ".join(fields)
    for block in blocks:
        line += "".join(f"\n{TEXT_TRACEBACK_PREFIX}{escape_text(part)}" for part in str(block).splitlines())
    return line


def text_record_renderer(max_chars: int) -> Callable[[logging.LogRecord], logging.LogRecord]:
    """Build the handler filter for the text format.

    Args:
        max_chars: Most characters per value.

    Returns:
        A filter that returns a copy of the record carrying its line in ``record.text``.
    """

    def render(record: logging.LogRecord) -> logging.LogRecord:
        rendered = logging.makeLogRecord(record.__dict__)
        rendered.text = format_text_line(record, request_id_var.get(), run_id_var.get(), max_chars)
        rendered.exc_info = None
        rendered.exc_text = None
        rendered.stack_info = None
        return rendered

    return render


def tolerate_unencodable(stream: TextIO) -> None:
    """Let a text stream write characters its encoding lacks as escapes instead of failing the log call.

    A Windows pipe or file may use cp1252, which has no code for many characters in paths or messages.

    Args:
        stream: Output stream; only real text streams with ``reconfigure`` are changed.
    """
    if not isinstance(stream, io.TextIOWrapper):
        return
    try:
        stream.reconfigure(errors="backslashreplace")
    except (ValueError, io.UnsupportedOperation):
        return


def setup_logging(settings: Settings, stream: TextIO | None = None) -> None:
    """Send every log line, including uvicorn's, to one handler on the root logger, as text or JSON.

    ``log_format`` picks the format: ``text`` (default, for people) or ``json`` (CI and deployments). Both carry
    the same event names and fields. Safe to call more than once: the previous BugProof handler is replaced, other
    handlers are kept.

    Args:
        settings: Application settings (``log_level``, ``log_format``, ``log_value_max_chars``).
        stream: Output stream; defaults to standard output.
    """
    target = stream if stream is not None else sys.stdout
    if settings.log_format == "text":
        tolerate_unencodable(target)
    handler = logging.StreamHandler(target)
    handler.set_name(HANDLER_NAME)
    if settings.log_format == "json":
        handler.setFormatter(logging.Formatter("%(json)s"))
        handler.addFilter(render_json_record)
    else:
        handler.setFormatter(logging.Formatter("%(text)s"))
        handler.addFilter(text_record_renderer(settings.log_value_max_chars))
    root = logging.getLogger()
    for existing in [h for h in root.handlers if h.get_name() == HANDLER_NAME]:
        root.removeHandler(existing)
        existing.close()
    root.addHandler(handler)
    root.setLevel(settings.log_level)
    for name in UVICORN_LOGGERS:
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    logging.getLogger("uvicorn.access").disabled = True
