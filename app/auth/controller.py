import base64
import hashlib
import hmac
import logging
import re
import secrets
from datetime import UTC, datetime
from urllib.parse import urlencode
from uuid import UUID

import httpx
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.model import CurrentUser, GitHubIdentity, LoginResult, LoginStart
from app.auth.repository import (
    consume_login_state,
    delete_expired_logins,
    delete_session,
    get_session_user,
    insert_login_state,
    insert_session,
    touch_session,
    upsert_user,
)
from app.core.config import Settings
from app.core.db import transaction
from app.core.errors import AppError, ErrorCode
from app.runs.repository import get_run_owner

logger = logging.getLogger(__name__)

SESSION_COOKIE_SECURE = "__Host-bugproof_session"
SESSION_COOKIE_PLAIN = "bugproof_session"
LOGIN_COOKIE_SECURE = "__Host-bugproof_login"
LOGIN_COOKIE_PLAIN = "bugproof_login"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
TOKEN_BYTES = 32
OPAQUE_VALUE_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,200}")
GITHUB_ERROR_PATTERN = re.compile(r"[a-z_]{1,64}")
JSON_ACCEPT = {"Accept": "application/json"}
GITHUB_API_ACCEPT = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
RUN_NOT_FOUND_MESSAGE = "Run not found"


def session_cookie_name(settings: Settings) -> str:
    """Name the session cookie so that its prefix always agrees with its Secure flag.

    Browsers drop a ``__Host-`` cookie that is not Secure, so the prefix is only used while the cookie is Secure.

    Args:
        settings: Application settings (``auth_cookie_secure``).

    Returns:
        ``__Host-bugproof_session`` when cookies are Secure, else ``bugproof_session``.
    """
    return SESSION_COOKIE_SECURE if settings.auth_cookie_secure else SESSION_COOKIE_PLAIN


def login_cookie_name(settings: Settings) -> str:
    """Name the short-lived cookie that binds a login's ``state`` to the browser that started it.

    Args:
        settings: Application settings (``auth_cookie_secure``).

    Returns:
        ``__Host-bugproof_login`` when cookies are Secure, else ``bugproof_login``.
    """
    return LOGIN_COOKIE_SECURE if settings.auth_cookie_secure else LOGIN_COOKIE_PLAIN


def new_secret() -> str:
    """Create a random URL-safe secret (session ID, CSRF token, OAuth state, PKCE verifier).

    Returns:
        43 characters with 256 bits of randomness.
    """
    return secrets.token_urlsafe(TOKEN_BYTES)


def hash_secret(value: str) -> str:
    """Hash a secret before it is stored, so a database leak does not reveal live session IDs.

    Args:
        value: Secret from a cookie or URL.

    Returns:
        Lowercase SHA-256 hex digest.
    """
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def is_opaque_value(value: str | None) -> bool:
    """Tell whether a cookie or query value has the shape of a secret this server made.

    Args:
        value: Value from the request.

    Returns:
        True for 16 to 200 URL-safe characters.
    """
    return value is not None and OPAQUE_VALUE_PATTERN.fullmatch(value) is not None


def pkce_challenge(verifier: str) -> str:
    """Derive the PKCE S256 challenge from a verifier.

    Args:
        verifier: PKCE code verifier.

    Returns:
        URL-safe base64 of its SHA-256, without padding.
    """
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def ensure_auth_configured(settings: Settings) -> tuple[str, str]:
    """Return the OAuth client credentials, or fail when login is not set up on this server.

    Args:
        settings: Application settings.

    Returns:
        ``(client_id, client_secret)``. Never log the secret.

    Raises:
        AppError: AUTH_NOT_CONFIGURED (503).
    """
    if settings.auth_github_client_id is None or settings.auth_github_client_secret is None:
        raise AppError(ErrorCode.AUTH_NOT_CONFIGURED, "Login is not configured on this server")
    return settings.auth_github_client_id, settings.auth_github_client_secret.get_secret_value()


def build_authorize_url(settings: Settings, client_id: str, state: str, challenge: str) -> str:
    """Build GitHub's authorization URL. No scope is asked for, so the app only sees the public profile.

    Args:
        settings: Application settings (``auth_github_authorize_url``, ``auth_callback_url``).
        client_id: OAuth client ID.
        state: Random single-use value, checked on the callback.
        challenge: PKCE S256 challenge.

    Returns:
        The URL to send the browser to.
    """
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": settings.auth_callback_url,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "allow_signup": "false",
        }
    )
    return f"{settings.auth_github_authorize_url}?{query}"


def is_admin_login(login: str, settings: Settings) -> bool:
    """Tell whether a GitHub login is an admin (sees every run).

    Args:
        login: GitHub login.
        settings: Application settings (``auth_admin_github_logins``).

    Returns:
        True when listed, compared without letter case.
    """
    return login.lower() in {name.lower() for name in settings.auth_admin_github_logins}


def is_login_allowed(login: str, settings: Settings) -> bool:
    """Tell whether a GitHub login may use this server.

    Args:
        login: GitHub login.
        settings: Application settings (``auth_allowed_github_logins``, ``auth_admin_github_logins``).

    Returns:
        True for admins, for everyone when the allowlist is empty, else only for listed logins.
    """
    if is_admin_login(login, settings) or not settings.auth_allowed_github_logins:
        return True
    return login.lower() in {name.lower() for name in settings.auth_allowed_github_logins}


def build_oauth_client(settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """Create the client for GitHub's OAuth endpoints, opened once at startup.

    It is separate from the GitHub API client on purpose: that one carries the server's own token, which must never
    be sent along with a user's login.

    Args:
        settings: Application settings.
        transport: Optional transport; tests pass an httpx.MockTransport.

    Returns:
        Configured httpx.AsyncClient without default credentials.
    """
    return httpx.AsyncClient(
        headers={"User-Agent": f"bugproof/{settings.app_version}"},
        timeout=httpx.Timeout(settings.http_timeout_s),
        limits=httpx.Limits(max_connections=settings.github_max_connections, max_keepalive_connections=2),
        transport=transport,
    )


async def start_login(engine: AsyncEngine, settings: Settings) -> LoginStart:
    """Start a GitHub login: store a single-use ``state`` with its PKCE verifier and build the redirect URL.

    Args:
        engine: Shared engine.
        settings: Application settings.

    Returns:
        The authorization URL and the plain ``state``, which the router also puts in the login cookie.

    Raises:
        AppError: AUTH_NOT_CONFIGURED; DB_UNAVAILABLE.
    """
    client_id, _ = ensure_auth_configured(settings)
    state = new_secret()
    verifier = new_secret()
    async with transaction(engine, settings) as conn:
        await delete_expired_logins(conn, settings.auth_session_idle_s)
        await insert_login_state(conn, hash_secret(state), verifier, settings.auth_login_state_ttl_s)
    return LoginStart(
        authorize_url=build_authorize_url(settings, client_id, state, pkce_challenge(verifier)), state=state
    )


def login_failed(reason: str) -> AppError:
    """Build the error for a login that cannot finish.

    Args:
        reason: Short machine-readable reason.

    Returns:
        AppError LOGIN_FAILED.
    """
    logger.info("login_failed", extra={"reason": reason})
    return AppError(ErrorCode.LOGIN_FAILED, "Login failed, please try again", {"reason": reason})


async def exchange_code(client: httpx.AsyncClient, code: str, verifier: str, settings: Settings) -> str:
    """Trade the authorization code for a short-lived user token. Not retried: a code works only once.

    Args:
        client: OAuth client.
        code: Code from the callback.
        verifier: PKCE verifier stored when the login started.
        settings: Application settings.

    Returns:
        The user's access token. Never log or store it.

    Raises:
        AppError: LOGIN_FAILED when GitHub refuses the code; UPSTREAM_FAILED when GitHub cannot be reached or
            answers with something unexpected.
    """
    client_id, client_secret = ensure_auth_configured(settings)
    try:
        response = await client.post(
            settings.auth_github_token_url,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "redirect_uri": settings.auth_callback_url,
                "code_verifier": verifier,
            },
            headers=JSON_ACCEPT,
        )
        data = response.json() if response.status_code == httpx.codes.OK else None
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("oauth_token_exchange_failed", extra={"exc_type": type(exc).__name__})
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub login is unavailable, try again later") from exc
    if not isinstance(data, dict):
        logger.warning("oauth_token_exchange_failed", extra={"status": response.status_code})
        raise AppError(ErrorCode.UPSTREAM_FAILED, "GitHub login is unavailable, try again later")
    token = data.get("access_token")
    if isinstance(token, str) and token:
        return token
    error = data.get("error")
    raise login_failed(error if isinstance(error, str) and GITHUB_ERROR_PATTERN.fullmatch(error) else "no_token")


async def fetch_identity(client: httpx.AsyncClient, token: str, settings: Settings) -> GitHubIdentity:
    """Read the logged-in user's GitHub ID and login.

    Args:
        client: OAuth client.
        token: The user's access token.
        settings: Application settings (``github_api_url``).

    Returns:
        GitHubIdentity.

    Raises:
        AppError: UPSTREAM_FAILED when the call fails or the answer has an unexpected shape.
    """
    try:
        response = await client.get(
            f"{settings.github_api_url}/user", headers=GITHUB_API_ACCEPT | {"Authorization": f"Bearer {token}"}
        )
        response.raise_for_status()
        return GitHubIdentity.model_validate(response.json())
    except (httpx.HTTPError, ValueError, ValidationError) as exc:
        logger.warning("oauth_identity_failed", extra={"exc_type": type(exc).__name__})
        raise AppError(ErrorCode.UPSTREAM_FAILED, "Could not read your GitHub profile, try again later") from exc


async def revoke_token(client: httpx.AsyncClient, token: str, settings: Settings) -> None:
    """Revoke the user's token once the identity is known, since the server never needs it again. Best effort.

    Args:
        client: OAuth client.
        token: The user's access token.
        settings: Application settings.
    """
    client_id, client_secret = ensure_auth_configured(settings)
    try:
        response = await client.request(
            "DELETE",
            f"{settings.github_api_url}/applications/{client_id}/token",
            auth=(client_id, client_secret),
            json={"access_token": token},
            headers=GITHUB_API_ACCEPT,
        )
    except httpx.HTTPError as exc:
        logger.warning("oauth_token_revoke_failed", extra={"exc_type": type(exc).__name__})
        return
    if response.status_code != httpx.codes.NO_CONTENT:
        logger.warning("oauth_token_revoke_failed", extra={"status": response.status_code})


async def finish_login(
    engine: AsyncEngine,
    client: httpx.AsyncClient,
    code: str | None,
    state: str | None,
    cookie_state: str | None,
    old_session_id: str | None,
    settings: Settings,
) -> LoginResult:
    """Finish a GitHub login and open a new session.

    The ``state`` must match the login cookie of this browser (no login CSRF) and is deleted before the code is
    used, so it works only once. A new session ID is always issued (no session fixation), and a session the browser
    already had is ended.

    Args:
        engine: Shared engine.
        client: OAuth client.
        code: ``code`` query parameter.
        state: ``state`` query parameter.
        cookie_state: Value of the login cookie.
        old_session_id: Session cookie the browser sent, if any.
        settings: Application settings.

    Returns:
        The new session ID (for the cookie only) and the user.

    Raises:
        AppError: AUTH_NOT_CONFIGURED; LOGIN_FAILED for a missing, mismatched, unknown, used or expired state or a
            refused code; LOGIN_NOT_ALLOWED; UPSTREAM_FAILED; DB_UNAVAILABLE.
    """
    ensure_auth_configured(settings)
    if not is_opaque_value(state) or not is_opaque_value(cookie_state) or not is_opaque_value(code):
        raise login_failed("missing_state_or_code")
    if not hmac.compare_digest(state.encode(), cookie_state.encode()):
        raise login_failed("state_mismatch")
    async with transaction(engine, settings) as conn:
        verifier = await consume_login_state(conn, hash_secret(state))
    if verifier is None:
        raise login_failed("state_unknown_or_expired")
    token = await exchange_code(client, code, verifier, settings)
    try:
        identity = await fetch_identity(client, token, settings)
    finally:
        await revoke_token(client, token, settings)
    if not is_login_allowed(identity.login, settings):
        logger.info("login_not_allowed", extra={"github_id": identity.id})
        raise AppError(ErrorCode.LOGIN_NOT_ALLOWED, "This GitHub account is not allowed on this server")
    session_id = new_secret()
    async with transaction(engine, settings) as conn:
        user = await upsert_user(conn, identity.id, identity.login)
        if is_opaque_value(old_session_id):
            await delete_session(conn, hash_secret(old_session_id))
        await insert_session(conn, hash_secret(session_id), user.id, new_secret(), settings.auth_session_absolute_s)
    logger.info("login_succeeded", extra={"user_id": str(user.id)})
    return LoginResult(session_id=session_id, user=user)


async def load_current_user(engine: AsyncEngine, session_id: str | None, settings: Settings) -> CurrentUser | None:
    """Resolve the session cookie to a user, and record activity at most every ``auth_session_touch_s``.

    Args:
        engine: Shared engine.
        session_id: Value of the session cookie.
        settings: Application settings.

    Returns:
        The user, or None when there is no live session or the login was taken off the allowlist.

    Raises:
        AppError: DB_UNAVAILABLE.
    """
    if not is_opaque_value(session_id):
        return None
    id_hash = hash_secret(session_id)
    async with transaction(engine, settings) as conn:
        found = await get_session_user(conn, id_hash, settings.auth_session_idle_s)
        if found is None or not is_login_allowed(found.login, settings):
            return None
        if (datetime.now(UTC) - found.last_seen_at).total_seconds() >= settings.auth_session_touch_s:
            await touch_session(conn, id_hash)
    return CurrentUser(
        id=found.user_id,
        github_id=found.github_id,
        login=found.login,
        is_admin=is_admin_login(found.login, settings),
        csrf_token=found.csrf_token,
    )


def check_csrf(method: str, origin: str | None, token: str | None, user: CurrentUser, settings: Settings) -> None:
    """Accept a state-changing request only from the UI's origin and with the session's CSRF token.

    Args:
        method: HTTP method.
        origin: ``Origin`` header.
        token: ``X-CSRF-Token`` header.
        user: Logged-in user, with the session's CSRF token.
        settings: Application settings (``auth_allowed_origins``).

    Raises:
        AppError: CSRF_FAILED (403) with ``reason`` ``origin`` or ``token``.
    """
    if method.upper() in SAFE_METHODS:
        return
    if origin is None or origin not in settings.auth_allowed_origins:
        raise AppError(ErrorCode.CSRF_FAILED, "Request blocked: unknown origin", {"reason": "origin"})
    if token is None or not hmac.compare_digest(token.encode(), user.csrf_token.encode()):
        raise AppError(
            ErrorCode.CSRF_FAILED,
            "Request blocked: missing or wrong CSRF token",
            {"reason": "token", "header": CSRF_HEADER},
        )


async def logout(engine: AsyncEngine, session_id: str | None, settings: Settings) -> None:
    """End a session.

    Args:
        engine: Shared engine.
        session_id: Value of the session cookie.
        settings: Application settings.

    Raises:
        AppError: DB_UNAVAILABLE.
    """
    if not is_opaque_value(session_id):
        return
    async with transaction(engine, settings) as conn:
        await delete_session(conn, hash_secret(session_id))


async def ensure_run_access(engine: AsyncEngine, run_id: UUID, user: CurrentUser, settings: Settings) -> None:
    """Let a user reach a run only when they own it or are an admin.

    Someone else's run answers exactly like a missing one, so run IDs cannot be probed.

    Args:
        engine: Shared engine.
        run_id: Run ID.
        user: Logged-in user.
        settings: Application settings.

    Raises:
        AppError: RUN_NOT_FOUND; DB_UNAVAILABLE.
    """
    async with transaction(engine, settings) as conn:
        exists, owner_id = await get_run_owner(conn, run_id)
    if not exists or (not user.is_admin and owner_id != user.id):
        raise AppError(ErrorCode.RUN_NOT_FOUND, RUN_NOT_FOUND_MESSAGE, {"run_id": str(run_id)})
