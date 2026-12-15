from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.responses import RedirectResponse

from app.auth.controller import (
    CSRF_HEADER,
    check_csrf,
    ensure_run_access,
    finish_login,
    load_current_user,
    login_cookie_name,
    logout,
    session_cookie_name,
    start_login,
)
from app.auth.model import CurrentUser, MeOut
from app.core.config import Settings, SettingsDep
from app.core.db import EngineDep, get_engine
from app.core.errors import AppError, ErrorCode

router = APIRouter()

NOT_LOGGED_IN_MESSAGE = "Log in to continue"
UI_RUNS_PATH = "/runs"


def get_oauth_client(request: Request) -> httpx.AsyncClient:
    """Return the shared OAuth client created at startup.

    Args:
        request: Incoming request.

    Returns:
        Shared httpx.AsyncClient without default credentials.
    """
    return request.app.state.oauth_client


OAuthClientDep = Annotated[httpx.AsyncClient, Depends(get_oauth_client)]


async def get_current_user(
    request: Request,
    settings: SettingsDep,
    origin: Annotated[str | None, Header(include_in_schema=False)] = None,
    csrf_token: Annotated[str | None, Header(alias=CSRF_HEADER, include_in_schema=False)] = None,
) -> CurrentUser:
    """Require a logged-in user; state-changing requests also need the UI's origin and the CSRF token.

    A request without a session cookie is refused before the database is touched.

    Args:
        request: Incoming request.
        settings: Application settings.
        origin: ``Origin`` header.
        csrf_token: ``X-CSRF-Token`` header.

    Returns:
        The user.

    Raises:
        AppError: UNAUTHORIZED (401) without a live session; CSRF_FAILED (403).
    """
    session_id = request.cookies.get(session_cookie_name(settings))
    user = None if session_id is None else await load_current_user(get_engine(request), session_id, settings)
    if user is None:
        raise AppError(ErrorCode.UNAUTHORIZED, NOT_LOGGED_IN_MESSAGE)
    check_csrf(request.method, origin, csrf_token, user, settings)
    return user


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]


async def require_run_access(run_id: UUID, user: CurrentUserDep, engine: EngineDep, settings: SettingsDep) -> UUID:
    """Require that the logged-in user owns the run in the path (or is an admin).

    Args:
        run_id: Run ID from the path.
        user: Logged-in user.
        engine: Shared engine.
        settings: Application settings.

    Returns:
        The run ID.

    Raises:
        AppError: RUN_NOT_FOUND for a missing run and for someone else's run alike.
    """
    await ensure_run_access(engine, run_id, user, settings)
    return run_id


OwnedRunId = Annotated[UUID, Depends(require_run_access)]


def set_cookie(response: Response, name: str, value: str, max_age: int, settings: Settings) -> None:
    """Set an HttpOnly, SameSite=Lax cookie on the whole site, Secure unless turned off for plain-http development.

    Args:
        response: Response to add the cookie to.
        name: Cookie name (its ``__Host-`` prefix follows ``auth_cookie_secure``).
        value: Cookie value.
        max_age: Lifetime in seconds.
        settings: Application settings.
    """
    response.set_cookie(
        name, value, max_age=max_age, path="/", secure=settings.auth_cookie_secure, httponly=True, samesite="lax"
    )


def clear_cookie(response: Response, name: str, settings: Settings) -> None:
    """Delete a cookie with the same attributes it was set with, which ``__Host-`` cookies require.

    Args:
        response: Response to add the deletion to.
        name: Cookie name.
        settings: Application settings.
    """
    response.delete_cookie(name, path="/", secure=settings.auth_cookie_secure, httponly=True, samesite="lax")


def ui_redirect(settings: Settings, path: str, error: ErrorCode | None = None) -> RedirectResponse:
    """Send the browser back to the UI, with an error code in the query when the login failed.

    Args:
        settings: Application settings (``auth_ui_url``).
        path: UI path.
        error: Error code to show, if any. Only our own codes go into the URL.

    Returns:
        303 redirect.
    """
    query = f"?{urlencode({'login_error': error.value})}" if error is not None else ""
    return RedirectResponse(f"{settings.auth_ui_url}{path}{query}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/login", response_class=RedirectResponse, status_code=status.HTTP_302_FOUND)
async def login_endpoint(engine: EngineDep, settings: SettingsDep) -> RedirectResponse:
    """Start a GitHub login (open this URL in the browser, not with fetch)."""
    try:
        start = await start_login(engine, settings)
    except AppError as exc:
        return ui_redirect(settings, "/", exc.code)
    response = RedirectResponse(start.authorize_url, status_code=status.HTTP_302_FOUND)
    set_cookie(response, login_cookie_name(settings), start.state, settings.auth_login_state_ttl_s, settings)
    return response


@router.get("/callback", response_class=RedirectResponse, status_code=status.HTTP_303_SEE_OTHER)
async def callback_endpoint(
    request: Request,
    engine: EngineDep,
    client: OAuthClientDep,
    settings: SettingsDep,
    code: str | None = None,
    state: str | None = None,
) -> RedirectResponse:
    """GitHub sends the browser here after the login; on success the session cookie is set."""
    try:
        result = await finish_login(
            engine,
            client,
            code,
            state,
            request.cookies.get(login_cookie_name(settings)),
            request.cookies.get(session_cookie_name(settings)),
            settings,
        )
    except AppError as exc:
        response = ui_redirect(settings, "/", exc.code)
        clear_cookie(response, login_cookie_name(settings), settings)
        return response
    response = ui_redirect(settings, UI_RUNS_PATH)
    clear_cookie(response, login_cookie_name(settings), settings)
    set_cookie(response, session_cookie_name(settings), result.session_id, settings.auth_session_absolute_s, settings)
    return response


@router.get("/me", response_model=MeOut)
async def me_endpoint(user: CurrentUserDep, settings: SettingsDep) -> MeOut:
    """Who is logged in, plus the CSRF token to send back on every POST."""
    return MeOut(
        login=user.login,
        github_id=user.github_id,
        is_admin=user.is_admin,
        csrf_token=user.csrf_token,
        publish_enabled=settings.publish_enabled,
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def logout_endpoint(request: Request, user: CurrentUserDep, engine: EngineDep, settings: SettingsDep) -> Response:
    """End the session and clear the cookie."""
    await logout(engine, request.cookies.get(session_cookie_name(settings)), settings)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_cookie(response, session_cookie_name(settings), settings)
    return response
