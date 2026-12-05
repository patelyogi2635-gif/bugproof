from typing import Any

import httpx
import pytest
from httpx import AsyncClient

from app.core.errors import STATUS_BY_CODE, ErrorCode, build_error_body, build_retry_after_header
from tests.conftest import SECRET_EXCEPTION_TEXT


def assert_error_shape(response: httpx.Response, status_code: int, code: str) -> dict[str, Any]:
    assert response.status_code == status_code
    body = response.json()
    assert set(body) == {"error"}
    error = body["error"]
    assert set(error) == {"code", "message", "request_id", "details"}
    assert error["code"] == code
    assert isinstance(error["message"], str)
    assert error["message"]
    assert isinstance(error["details"], dict)
    assert error["request_id"] == response.headers["x-request-id"]
    return error


def test_every_error_code_has_a_status() -> None:
    assert set(STATUS_BY_CODE) == set(ErrorCode)


def test_build_error_body_defaults_details_to_empty_dict() -> None:
    body = build_error_body(ErrorCode.CLONE_FAILED, "Clone failed", "req-1")

    assert body == {"error": {"code": "clone_failed", "message": "Clone failed", "request_id": "req-1", "details": {}}}


async def test_app_error_uses_mapped_status_and_keeps_details(client: AsyncClient) -> None:
    response = await client.get("/_test/app-error")

    error = assert_error_shape(response, 404, "repo_not_found")
    assert error["message"] == "Repository not found: a/b"
    assert error["details"] == {"repo": "a/b"}


async def test_server_side_app_error_has_empty_details(client: AsyncClient) -> None:
    response = await client.get("/_test/upstream-error")

    error = assert_error_shape(response, 502, "upstream_failed")
    assert error["details"] == {}


async def test_validation_error_lists_fields_without_echoing_input(client: AsyncClient) -> None:
    response = await client.post("/_test/echo", json={"name": "ok-name", "count": "not-a-number-secret"})

    error = assert_error_shape(response, 422, "validation_error")
    assert [item["loc"] for item in error["details"]["errors"]] == [["body", "count"]]
    assert "not-a-number-secret" not in response.text


async def test_malformed_json_body_is_a_validation_error(client: AsyncClient) -> None:
    response = await client.post("/_test/echo", content=b"{not json", headers={"Content-Type": "application/json"})

    assert_error_shape(response, 422, "validation_error")


async def test_unknown_route_returns_not_found(client: AsyncClient) -> None:
    response = await client.get("/does-not-exist")

    assert_error_shape(response, 404, "not_found")


async def test_wrong_method_returns_method_not_allowed_with_allow_header(client: AsyncClient) -> None:
    response = await client.get("/_test/echo")

    assert_error_shape(response, 405, "method_not_allowed")
    assert "POST" in response.headers["allow"]


async def test_legacy_http_exception_keeps_status_and_gets_standard_shape(client: AsyncClient) -> None:
    response = await client.get("/_test/http-exception")

    error = assert_error_shape(response, 429, "http_error")
    assert error["message"] == "GitHub rate limit reached"


async def test_unexpected_exception_returns_generic_500_without_leaking(client: AsyncClient) -> None:
    response = await client.get("/_test/boom")

    error = assert_error_shape(response, 500, "internal_error")
    assert error["message"] == "Internal server error"
    assert SECRET_EXCEPTION_TEXT not in response.text
    assert "Traceback" not in response.text


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        ({"retry_after_s": 30}, {"Retry-After": "30"}),
        ({"retry_after_s": 0}, {"Retry-After": "0"}),
        ({}, None),
        ({"retry_after_s": -1}, None),
        ({"retry_after_s": "30"}, None),
        ({"retry_after_s": True}, None),
        ({"retry_after_s": 1.5}, None),
    ],
)
def test_retry_after_header_only_for_valid_seconds(details: dict[str, Any], expected: dict[str, str] | None) -> None:
    assert build_retry_after_header(details) == expected
