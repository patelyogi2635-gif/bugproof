import logging
from collections.abc import Mapping, Sequence
from enum import StrEnum
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import get_request_id

logger = logging.getLogger(__name__)

INTERNAL_ERROR_MESSAGE = "Internal server error"
VALIDATION_ERROR_MESSAGE = "Request validation failed"
FALLBACK_HTTP_ERROR_MESSAGE = "HTTP error"
RETRY_AFTER_DETAIL = "retry_after_s"


class ErrorCode(StrEnum):
    VALIDATION_ERROR = "validation_error"
    NOT_FOUND = "not_found"
    METHOD_NOT_ALLOWED = "method_not_allowed"
    HTTP_ERROR = "http_error"
    INTERNAL_ERROR = "internal_error"
    INVALID_REPO_URL = "invalid_repo_url"
    REPO_NOT_FOUND = "repo_not_found"
    REPO_LIMIT_EXCEEDED = "repo_limit_exceeded"
    GITHUB_RATE_LIMITED = "github_rate_limited"
    UPSTREAM_FAILED = "upstream_failed"
    CLONE_FAILED = "clone_failed"
    PATH_NOT_ALLOWED = "path_not_allowed"
    SERVER_BUSY = "server_busy"
    SANDBOX_TIMEOUT = "sandbox_timeout"
    SANDBOX_UNAVAILABLE = "sandbox_unavailable"
    SANDBOX_FAILED = "sandbox_failed"
    LLM_UNAVAILABLE = "llm_unavailable"
    LLM_BUDGET_EXCEEDED = "llm_budget_exceeded"
    LLM_INVALID_OUTPUT = "llm_invalid_output"
    REPO_MAP_FAILED = "repo_map_failed"
    RUN_NOT_FOUND = "run_not_found"
    INVALID_RUN_TRANSITION = "invalid_run_transition"
    DB_UNAVAILABLE = "db_unavailable"
    SCHEMA_OUTDATED = "schema_outdated"
    WORKER_LOST = "worker_lost"
    RUN_TIMEOUT = "run_timeout"
    LEASE_LOST = "lease_lost"
    MAP_NOT_READY = "map_not_ready"
    BASELINE_NOT_READY = "baseline_not_ready"
    SCAN_NOT_READY = "scan_not_ready"
    FINDING_NOT_FOUND = "finding_not_found"
    REPORT_NOT_READY = "report_not_ready"
    UNAUTHORIZED = "unauthorized"
    PUBLISH_DISABLED = "publish_disabled"
    REPO_NOT_ALLOWED = "repo_not_allowed"
    PUBLISH_NO_ACCESS = "publish_no_access"
    PUBLISH_CONFLICT = "publish_conflict"
    NOTHING_TO_PUBLISH = "nothing_to_publish"
    PUBLICATION_NOT_FOUND = "publication_not_found"
    AUTH_NOT_CONFIGURED = "auth_not_configured"
    LOGIN_FAILED = "login_failed"
    LOGIN_NOT_ALLOWED = "login_not_allowed"
    CSRF_FAILED = "csrf_failed"
    QUOTA_EXCEEDED = "quota_exceeded"


STATUS_BY_CODE: dict[ErrorCode, HTTPStatus] = {
    ErrorCode.VALIDATION_ERROR: HTTPStatus.UNPROCESSABLE_ENTITY,
    ErrorCode.NOT_FOUND: HTTPStatus.NOT_FOUND,
    ErrorCode.METHOD_NOT_ALLOWED: HTTPStatus.METHOD_NOT_ALLOWED,
    ErrorCode.HTTP_ERROR: HTTPStatus.BAD_REQUEST,
    ErrorCode.INTERNAL_ERROR: HTTPStatus.INTERNAL_SERVER_ERROR,
    ErrorCode.INVALID_REPO_URL: HTTPStatus.UNPROCESSABLE_ENTITY,
    ErrorCode.REPO_NOT_FOUND: HTTPStatus.NOT_FOUND,
    ErrorCode.REPO_LIMIT_EXCEEDED: HTTPStatus.UNPROCESSABLE_ENTITY,
    ErrorCode.GITHUB_RATE_LIMITED: HTTPStatus.TOO_MANY_REQUESTS,
    ErrorCode.UPSTREAM_FAILED: HTTPStatus.BAD_GATEWAY,
    ErrorCode.CLONE_FAILED: HTTPStatus.BAD_GATEWAY,
    ErrorCode.PATH_NOT_ALLOWED: HTTPStatus.FORBIDDEN,
    ErrorCode.SERVER_BUSY: HTTPStatus.SERVICE_UNAVAILABLE,
    ErrorCode.SANDBOX_TIMEOUT: HTTPStatus.GATEWAY_TIMEOUT,
    ErrorCode.SANDBOX_UNAVAILABLE: HTTPStatus.SERVICE_UNAVAILABLE,
    ErrorCode.SANDBOX_FAILED: HTTPStatus.INTERNAL_SERVER_ERROR,
    ErrorCode.LLM_UNAVAILABLE: HTTPStatus.SERVICE_UNAVAILABLE,
    ErrorCode.LLM_BUDGET_EXCEEDED: HTTPStatus.UNPROCESSABLE_ENTITY,
    ErrorCode.LLM_INVALID_OUTPUT: HTTPStatus.BAD_GATEWAY,
    ErrorCode.REPO_MAP_FAILED: HTTPStatus.INTERNAL_SERVER_ERROR,
    ErrorCode.RUN_NOT_FOUND: HTTPStatus.NOT_FOUND,
    ErrorCode.FINDING_NOT_FOUND: HTTPStatus.NOT_FOUND,
    ErrorCode.INVALID_RUN_TRANSITION: HTTPStatus.CONFLICT,
    ErrorCode.DB_UNAVAILABLE: HTTPStatus.SERVICE_UNAVAILABLE,
    ErrorCode.SCHEMA_OUTDATED: HTTPStatus.SERVICE_UNAVAILABLE,
    ErrorCode.WORKER_LOST: HTTPStatus.INTERNAL_SERVER_ERROR,
    ErrorCode.RUN_TIMEOUT: HTTPStatus.GATEWAY_TIMEOUT,
    ErrorCode.LEASE_LOST: HTTPStatus.CONFLICT,
    ErrorCode.MAP_NOT_READY: HTTPStatus.CONFLICT,
    ErrorCode.BASELINE_NOT_READY: HTTPStatus.CONFLICT,
    ErrorCode.SCAN_NOT_READY: HTTPStatus.CONFLICT,
    ErrorCode.REPORT_NOT_READY: HTTPStatus.CONFLICT,
    ErrorCode.UNAUTHORIZED: HTTPStatus.UNAUTHORIZED,
    ErrorCode.PUBLISH_DISABLED: HTTPStatus.FORBIDDEN,
    ErrorCode.REPO_NOT_ALLOWED: HTTPStatus.FORBIDDEN,
    ErrorCode.PUBLISH_NO_ACCESS: HTTPStatus.FORBIDDEN,
    ErrorCode.PUBLISH_CONFLICT: HTTPStatus.CONFLICT,
    ErrorCode.NOTHING_TO_PUBLISH: HTTPStatus.CONFLICT,
    ErrorCode.PUBLICATION_NOT_FOUND: HTTPStatus.NOT_FOUND,
    ErrorCode.AUTH_NOT_CONFIGURED: HTTPStatus.SERVICE_UNAVAILABLE,
    ErrorCode.LOGIN_FAILED: HTTPStatus.BAD_REQUEST,
    ErrorCode.LOGIN_NOT_ALLOWED: HTTPStatus.FORBIDDEN,
    ErrorCode.CSRF_FAILED: HTTPStatus.FORBIDDEN,
    ErrorCode.QUOTA_EXCEEDED: HTTPStatus.TOO_MANY_REQUESTS,
}

CODE_BY_HTTP_STATUS: dict[int, ErrorCode] = {
    HTTPStatus.NOT_FOUND: ErrorCode.NOT_FOUND,
    HTTPStatus.METHOD_NOT_ALLOWED: ErrorCode.METHOD_NOT_ALLOWED,
    HTTPStatus.UNPROCESSABLE_ENTITY: ErrorCode.VALIDATION_ERROR,
}


class AppError(Exception):
    def __init__(self, code: ErrorCode, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def build_error_body(
    code: ErrorCode,
    message: str,
    request_id: str | None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the single error body shape used by every error response.

    Args:
        code: Machine-readable error code.
        message: Human-readable message that is safe to show to clients.
        request_id: ID of the failing request, for support and log lookup.
        details: Extra structured information; an empty dict when there is none.

    Returns:
        ``{"error": {"code", "message", "request_id", "details"}}``.
    """
    return {
        "error": {
            "code": code.value,
            "message": message,
            "request_id": request_id,
            "details": dict(details or {}),
        }
    }


def error_response(
    code: ErrorCode,
    message: str,
    details: Mapping[str, Any] | None = None,
    status_code: int | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """Create the JSON error response for the current request.

    Args:
        code: Machine-readable error code.
        message: Client-safe message.
        details: Extra structured information.
        status_code: HTTP status; defaults to the status mapped to ``code``.
        headers: Extra response headers, for example ``Allow`` on a 405.

    Returns:
        JSONResponse with the standard error body.
    """
    return JSONResponse(
        status_code=status_code or STATUS_BY_CODE[code],
        content=build_error_body(code, message, get_request_id(), details),
        headers=headers,
    )


def summarize_validation_errors(errors: Sequence[Any]) -> list[dict[str, Any]]:
    """Keep only where and why validation failed, never the submitted values.

    Args:
        errors: Errors from ``RequestValidationError.errors()``.

    Returns:
        List of ``{"loc", "msg", "type"}`` dictionaries.
    """
    return [
        {"loc": list(error.get("loc", ())), "msg": error.get("msg", ""), "type": error.get("type", "")}
        for error in errors
    ]


def build_retry_after_header(details: Mapping[str, Any]) -> dict[str, str] | None:
    """Build a Retry-After header when an error tells the client how long to wait.

    Args:
        details: Details of an AppError.

    Returns:
        ``{"Retry-After": "<seconds>"}`` when ``details["retry_after_s"]`` is a non-negative int, otherwise None.
    """
    value = details.get(RETRY_AFTER_DETAIL)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return {"Retry-After": str(value)}
    return None


async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
    """Turn an AppError raised by a controller into its mapped HTTP response.

    A ``retry_after_s`` integer in the details also becomes a Retry-After header.

    Args:
        request: Failing request.
        exc: Raised AppError.

    Returns:
        Error response with the status mapped to the error code.
    """
    status_code = STATUS_BY_CODE[exc.code]
    level = logging.ERROR if status_code >= HTTPStatus.INTERNAL_SERVER_ERROR else logging.INFO
    logger.log(level, "app_error", extra={"code": exc.code.value, "status": int(status_code)})
    return error_response(exc.code, exc.message, exc.details, headers=build_retry_after_header(exc.details))


async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Turn a request validation failure into a 422 response listing the invalid fields.

    Args:
        request: Failing request.
        exc: Validation error raised by FastAPI.

    Returns:
        422 error response.
    """
    errors = summarize_validation_errors(exc.errors())
    logger.info("validation_error", extra={"error_count": len(errors)})
    return error_response(ErrorCode.VALIDATION_ERROR, VALIDATION_ERROR_MESSAGE, {"errors": errors})


async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Give framework errors (unknown route, wrong method, legacy HTTPException) the standard shape.

    Args:
        request: Failing request.
        exc: HTTP exception raised by Starlette or FastAPI.

    Returns:
        Error response that keeps the original status and headers.
    """
    code = CODE_BY_HTTP_STATUS.get(exc.status_code, ErrorCode.HTTP_ERROR)
    message = exc.detail if isinstance(exc.detail, str) else FALLBACK_HTTP_ERROR_MESSAGE
    return error_response(code, message, status_code=exc.status_code, headers=exc.headers)


def register_error_handlers(app: FastAPI) -> None:
    """Install the global exception handlers.

    Unexpected exceptions are handled by the request context middleware, which still knows the request ID.

    Args:
        app: FastAPI application.
    """
    app.add_exception_handler(AppError, handle_app_error)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, handle_http_exception)
