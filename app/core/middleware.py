import logging
import re
import time
import uuid
from http import HTTPStatus

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.errors import INTERNAL_ERROR_MESSAGE, ErrorCode, error_response
from app.core.logging import request_id_var

REQUEST_ID_HEADER = "X-Request-ID"
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]+")

logger = logging.getLogger(__name__)


def read_header(scope: Scope, name: str) -> str | None:
    """Read one request header from an ASGI scope.

    Args:
        scope: ASGI HTTP scope.
        name: Header name, any letter case.

    Returns:
        The header value, or None when it is missing.
    """
    target = name.lower().encode("latin-1")
    for key, value in scope.get("headers", []):
        if key.lower() == target:
            return value.decode("latin-1")
    return None


def choose_request_id(incoming: str | None, max_length: int) -> str:
    """Reuse a caller's request ID only when it is short and safe, otherwise create a new one.

    Args:
        incoming: Value of the X-Request-ID request header, if any.
        max_length: Longest accepted incoming ID.

    Returns:
        Request ID to use for this request.
    """
    if incoming is not None and len(incoming) <= max_length and REQUEST_ID_PATTERN.fullmatch(incoming):
        return incoming
    return uuid.uuid4().hex


def request_context_middleware(app: ASGIApp, max_request_id_length: int) -> ASGIApp:
    """Wrap the app so every HTTP request gets a request ID, an access log line and a JSON 500 on crashes.

    Pure ASGI middleware: it does not buffer responses, so streaming and SSE keep working.

    Args:
        app: Next ASGI application.
        max_request_id_length: Longest accepted incoming request ID.

    Returns:
        ASGI application with request context.
    """

    async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        request_id = choose_request_id(read_header(scope, REQUEST_ID_HEADER), max_request_id_length)
        token = request_id_var.set(request_id)
        started_at = time.perf_counter()
        status_code = int(HTTPStatus.INTERNAL_SERVER_ERROR)
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await app(scope, receive, send_with_request_id)
        except Exception:
            logger.exception("unhandled_error")
            if response_started:
                raise
            response = error_response(ErrorCode.INTERNAL_ERROR, INTERNAL_ERROR_MESSAGE)
            await response(scope, receive, send_with_request_id)
        finally:
            logger.info(
                "request_completed",
                extra={
                    "method": scope["method"],
                    "path": scope["path"],
                    "status": status_code,
                    "duration_ms": round((time.perf_counter() - started_at) * 1000, 1),
                },
            )
            request_id_var.reset(token)

    return middleware


API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Resource-Policy": "same-origin",
}
NO_STORE_PREFIXES = ("/auth/",)


def security_headers(path: str, docs_paths: frozenset[str]) -> dict[str, str]:
    """Choose the security headers for one response.

    The API only returns JSON, SSE and Markdown text, so its CSP allows nothing. The interactive docs pages load
    scripts and styles from a CDN, so they keep the browser default. Auth answers (the CSRF token) are never cached.

    Args:
        path: Request path.
        docs_paths: Paths of the docs pages.

    Returns:
        Header names and values.
    """
    headers = dict(SECURITY_HEADERS)
    if path not in docs_paths:
        headers["Content-Security-Policy"] = API_CSP
    if path.startswith(NO_STORE_PREFIXES):
        headers["Cache-Control"] = "no-store"
    return headers


def security_headers_middleware(app: ASGIApp, docs_paths: frozenset[str]) -> ASGIApp:
    """Add security headers to every HTTP response without buffering it (SSE keeps streaming).

    Args:
        app: Next ASGI application.
        docs_paths: Paths of the docs pages, which keep the default CSP.

    Returns:
        ASGI application.
    """

    async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        extra = security_headers(scope["path"], docs_paths)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in extra.items():
                    headers[name] = value
            await send(message)

        await app(scope, receive, send_with_headers)

    return middleware
