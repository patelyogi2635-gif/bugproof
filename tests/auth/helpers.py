from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.controller import hash_secret, new_secret
from app.auth.model import CurrentUser
from app.auth.repository import insert_session, upsert_user
from app.auth.routers import get_current_user
from app.core.config import Settings
from app.core.db import transaction

ADMIN_LOGIN = "test-admin"
ADMIN_GITHUB_ID = 900_001
UI_ORIGIN = "http://localhost:5173"


async def create_user(
    engine: AsyncEngine, settings: Settings, login: str, github_id: int, is_admin: bool = False
) -> CurrentUser:
    """Store a user and describe them as the API's current user, without a session.

    Args:
        engine: Test engine.
        settings: Settings.
        login: GitHub login.
        github_id: GitHub user ID.
        is_admin: Whether the user is treated as an admin.

    Returns:
        CurrentUser with a random CSRF token.
    """
    async with transaction(engine, settings) as conn:
        user = await upsert_user(conn, github_id, login)
    return CurrentUser(id=user.id, github_id=github_id, login=login, is_admin=is_admin, csrf_token=new_secret())


async def act_as_admin(app: FastAPI, engine: AsyncEngine, settings: Settings) -> CurrentUser:
    """Let every request of a test act as a stored admin, skipping cookies and CSRF (tested in tests/auth).

    Args:
        app: Application under test.
        engine: Test engine.
        settings: Settings.

    Returns:
        The admin user.
    """
    admin = await create_user(engine, settings, ADMIN_LOGIN, ADMIN_GITHUB_ID, is_admin=True)
    app.dependency_overrides[get_current_user] = lambda: admin
    return admin


async def open_session(engine: AsyncEngine, settings: Settings, login: str, github_id: int) -> tuple[str, str]:
    """Store a user with a live session, as a finished GitHub login would.

    Args:
        engine: Test engine.
        settings: Settings.
        login: GitHub login.
        github_id: GitHub user ID.

    Returns:
        ``(session_id, csrf_token)``.
    """
    session_id = new_secret()
    csrf_token = new_secret()
    async with transaction(engine, settings) as conn:
        user = await upsert_user(conn, github_id, login)
        await insert_session(conn, hash_secret(session_id), user.id, csrf_token, settings.auth_session_absolute_s)
    return session_id, csrf_token
