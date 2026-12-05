import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, TextIO

HANDLER_NAME = "bugproof_json"
RESERVED_RECORD_FIELDS = frozenset(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "color_message"}
UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")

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


def setup_logging(level: str, stream: TextIO | None = None) -> None:
    """Send every log line, including uvicorn's, to one JSON handler on the root logger.

    Safe to call more than once: the previous BugProof handler is replaced, other handlers are kept.

    Args:
        level: Root log level, for example "INFO".
        stream: Output stream; defaults to standard output.
    """
    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.set_name(HANDLER_NAME)
    handler.setFormatter(logging.Formatter("%(json)s"))
    handler.addFilter(render_json_record)
    root = logging.getLogger()
    for existing in [h for h in root.handlers if h.get_name() == HANDLER_NAME]:
        root.removeHandler(existing)
        existing.close()
    root.addHandler(handler)
    root.setLevel(level)
    for name in UVICORN_LOGGERS:
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    logging.getLogger("uvicorn.access").disabled = True
