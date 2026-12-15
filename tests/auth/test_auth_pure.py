from datetime import UTC, datetime
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi import Response
from httpx import AsyncClient
from pydantic import ValidationError

from app.auth.controller import (
    build_authorize_url,
    check_csrf,
    hash_secret,
    is_admin_login,
    is_login_allowed,
    is_opaque_value,
    login_cookie_name,
    new_secret,
    pkce_challenge,
    session_cookie_name,
)
from app.auth.model import CurrentUser
from app.auth.routers import clear_cookie, set_cookie
from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.core.middleware import API_CSP
from app.runs.controller import build_quota, quota_exceeded, utc_day_start

UI = "http://localhost:5173"
USER = CurrentUser(id=uuid4(), github_id=7, login="alice", csrf_token="c" * 43)


def auth_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "auth_github_client_id": "client-123",
        "auth_github_client_secret": "secret-value-0123456789",
        **overrides,
    }
    return Settings(_env_file=None, **values)


def parse_set_cookie(response: Response) -> tuple[str, str, SimpleCookie]:
    header = response.headers["set-cookie"]
    cookie = SimpleCookie()
    cookie.load(header)
    (name,) = cookie.keys()
    return name, header, cookie


@pytest.mark.parametrize("secure", [True, False])
@pytest.mark.parametrize("name_of", [session_cookie_name, login_cookie_name])
def test_cookie_name_and_secure_flag_always_agree(secure: bool, name_of: object) -> None:
    settings = auth_settings(auth_cookie_secure=secure)
    response = Response()

    set_cookie(response, name_of(settings), new_secret(), 60, settings)

    name, header, cookie = parse_set_cookie(response)
    assert name.startswith("__Host-") == secure
    assert bool(cookie[name]["secure"]) == secure
    assert cookie[name]["httponly"] is True
    assert cookie[name]["samesite"].lower() == "lax"
    assert cookie[name]["path"] == "/"
    assert "domain" not in header.lower()


@pytest.mark.parametrize("secure", [True, False])
def test_clearing_a_cookie_keeps_its_attributes(secure: bool) -> None:
    settings = auth_settings(auth_cookie_secure=secure)
    response = Response()

    clear_cookie(response, session_cookie_name(settings), settings)

    name, _, cookie = parse_set_cookie(response)
    assert name.startswith("__Host-") == secure == bool(cookie[name]["secure"])
    assert cookie[name]["max-age"] == "0"


def test_pkce_challenge_matches_rfc_7636_example() -> None:
    assert (
        pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    )


def test_authorize_url_asks_for_no_scope_and_uses_pkce() -> None:
    settings = auth_settings()

    url = build_authorize_url(settings, "client-123", "state-value-0123456789", "challenge")

    parts = urlsplit(url)
    query = parse_qs(parts.query)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == settings.auth_github_authorize_url
    assert query == {
        "client_id": ["client-123"],
        "redirect_uri": [settings.auth_callback_url],
        "state": ["state-value-0123456789"],
        "code_challenge": ["challenge"],
        "code_challenge_method": ["S256"],
        "allow_signup": ["false"],
    }


def test_secrets_are_random_and_hashed() -> None:
    first, second = new_secret(), new_secret()

    assert first != second and is_opaque_value(first)
    assert hash_secret(first) != first and len(hash_secret(first)) == 64


@pytest.mark.parametrize("value", [None, "", "short", "a" * 201, "has space 0123456789", "semi;colon0123456789"])
def test_odd_cookie_values_are_not_secrets(value: str | None) -> None:
    assert not is_opaque_value(value)


def test_login_allowlist_and_admins_ignore_letter_case() -> None:
    settings = auth_settings(auth_allowed_github_logins="Alice,bob", auth_admin_github_logins="Root")

    assert is_login_allowed("alice", settings) and is_login_allowed("BOB", settings)
    assert is_login_allowed("root", settings) and is_admin_login("ROOT", settings)
    assert not is_login_allowed("mallory", settings) and not is_admin_login("alice", settings)


def test_empty_allowlist_lets_everyone_in() -> None:
    assert is_login_allowed("anyone", auth_settings())


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_safe_methods_need_no_csrf_token(method: str) -> None:
    check_csrf(method, None, None, USER, auth_settings())


@pytest.mark.parametrize(
    ("origin", "token", "reason"),
    [
        (None, USER.csrf_token, "origin"),
        ("https://evil.example", USER.csrf_token, "origin"),
        ("null", USER.csrf_token, "origin"),
        (UI, None, "token"),
        (UI, "", "token"),
        (UI, "c" * 42 + "d", "token"),
        (UI, "ü" * 43, "token"),
    ],
)
def test_state_changing_request_without_origin_and_token_is_refused(
    origin: str | None, token: str | None, reason: str
) -> None:
    with pytest.raises(AppError) as caught:
        check_csrf("POST", origin, token, USER, auth_settings())

    assert caught.value.code == ErrorCode.CSRF_FAILED
    assert caught.value.details["reason"] == reason
    assert USER.csrf_token not in str(caught.value.details)


def test_state_changing_request_with_origin_and_token_passes() -> None:
    check_csrf("POST", UI, USER.csrf_token, USER, auth_settings())


def test_client_id_and_secret_come_together() -> None:
    with pytest.raises(ValidationError, match="must be set together") as caught:
        Settings(_env_file=None, auth_github_client_secret="secret-value-0123456789")

    assert "secret-value-0123456789" not in str(caught.value)


@pytest.mark.parametrize(
    "overrides",
    [
        {"auth_ui_url": "https://elsewhere.example"},
        {"auth_callback_url": "https://elsewhere.example/api/auth/callback"},
        {"auth_allowed_origins": "https://ui.example/path"},
        {"auth_admin_github_logins": "bad login"},
        {"auth_allowed_github_logins": "-dash-first"},
        {"cors_allowed_origins": "*"},
        {"auth_session_idle_s": 7200, "auth_session_absolute_s": 3600},
        {"auth_admin_github_logins": "[1, 2]"},
    ],
)
def test_bad_auth_settings_are_refused(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        auth_settings(**overrides)


def test_lists_accept_commas_or_json() -> None:
    assert auth_settings(auth_admin_github_logins=" alice , bob ,").auth_admin_github_logins == ("alice", "bob")
    assert auth_settings(auth_admin_github_logins='["carol"]').auth_admin_github_logins == ("carol",)


def test_production_origin_setup_is_accepted() -> None:
    settings = auth_settings(
        auth_ui_url="https://bugproof.example",
        auth_callback_url="https://bugproof.example/api/auth/callback",
        auth_allowed_origins="https://bugproof.example",
    )

    assert settings.auth_allowed_origins == ("https://bugproof.example",)


def test_quota_resets_at_the_next_utc_midnight() -> None:
    now = datetime(2026, 12, 13, 22, 30, tzinfo=UTC)

    quota = build_quota(4, 3, now)

    assert utc_day_start(now) == datetime(2026, 12, 13, tzinfo=UTC)
    assert (quota.used_today, quota.per_day, quota.remaining) == (4, 3, 0)
    assert quota.resets_at == datetime(2026, 12, 14, tzinfo=UTC)
    assert build_quota(1, None, now).remaining is None


def test_quota_error_tells_when_to_retry() -> None:
    error = quota_exceeded("user", 3, datetime(2026, 12, 13, 23, 59, 30, tzinfo=UTC))

    assert error.code == ErrorCode.QUOTA_EXCEEDED
    assert error.details["retry_after_s"] == 30 and error.details["scope"] == "user"


async def test_api_responses_carry_security_headers(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert response.headers["content-security-policy"] == API_CSP
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"


async def test_docs_page_keeps_its_scripts(client: AsyncClient) -> None:
    response = await client.get("/docs")

    assert response.status_code == 200
    assert "content-security-policy" not in response.headers


async def test_cors_is_off_by_default(client: AsyncClient) -> None:
    response = await client.options(
        "/runs", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"}
    )

    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/auth/me"),
        ("POST", "/auth/logout"),
        ("GET", "/runs"),
        ("POST", "/runs"),
        ("GET", "/runs/quota"),
        ("GET", f"/runs/{uuid4()}"),
        ("GET", f"/runs/{uuid4()}/events"),
        ("GET", f"/runs/{uuid4()}/report"),
        ("POST", f"/runs/{uuid4()}/approve"),
        ("POST", f"/runs/{uuid4()}/reject"),
        ("GET", f"/runs/{uuid4()}/publication"),
    ],
)
async def test_every_user_route_needs_login(client: AsyncClient, method: str, path: str) -> None:
    response = await client.request(method, path, json={"repo_url": "https://github.com/octo/demo"})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
