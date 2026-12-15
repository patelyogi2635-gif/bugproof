from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Interval,
    String,
    Table,
    Text,
    Uuid,
    delete,
    func,
    insert,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.model import SessionUser, UserRecord
from app.core.db import metadata

HASH_CHECK = "~ '^[0-9a-f]{64}$'"

users = Table(
    "users",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("github_id", BigInteger, nullable=False, unique=True),
    Column("login", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_login_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("github_id >= 1", name="github_id_positive"),
)

sessions = Table(
    "sessions",
    metadata,
    Column("id_hash", String(64), primary_key=True),
    Column("user_id", Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("csrf_token", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(f"id_hash {HASH_CHECK}", name="id_hash_hex"),
    Index("ix_sessions_user_id", "user_id"),
    Index("ix_sessions_expires_at", "expires_at"),
)

login_states = Table(
    "login_states",
    metadata,
    Column("state_hash", String(64), primary_key=True),
    Column("code_verifier", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(f"state_hash {HASH_CHECK}", name="state_hash_hex"),
    Index("ix_login_states_expires_at", "expires_at"),
)


def seconds(value: int) -> object:
    """Bind a number of seconds as a Postgres interval.

    Args:
        value: Seconds.

    Returns:
        A bound interval literal.
    """
    return literal(timedelta(seconds=value), Interval)


async def insert_login_state(conn: AsyncConnection, state_hash: str, code_verifier: str, ttl_s: int) -> None:
    """Store a pending login until it is used or ``ttl_s`` passes.

    Args:
        conn: Connection inside an open transaction.
        state_hash: SHA-256 of the OAuth ``state`` value.
        code_verifier: PKCE verifier for this login.
        ttl_s: Seconds the login may take.
    """
    await conn.execute(
        insert(login_states).values(
            state_hash=state_hash, code_verifier=code_verifier, expires_at=func.now() + seconds(ttl_s)
        )
    )


async def consume_login_state(conn: AsyncConnection, state_hash: str) -> str | None:
    """Delete a pending login and return its PKCE verifier, so each ``state`` works exactly once.

    Args:
        conn: Connection inside an open transaction.
        state_hash: SHA-256 of the ``state`` GitHub sent back.

    Returns:
        The code verifier, or None when the state is unknown, already used or expired.
    """
    statement = (
        delete(login_states)
        .where(login_states.c.state_hash == state_hash, login_states.c.expires_at > func.now())
        .returning(login_states.c.code_verifier)
    )
    return (await conn.execute(statement)).scalar_one_or_none()


async def delete_expired_logins(conn: AsyncConnection, idle_s: int) -> None:
    """Remove pending logins and sessions that can no longer be used.

    Args:
        conn: Connection inside an open transaction.
        idle_s: Session idle limit in seconds.
    """
    await conn.execute(delete(login_states).where(login_states.c.expires_at <= func.now()))
    await conn.execute(
        delete(sessions).where(
            or_(sessions.c.expires_at <= func.now(), sessions.c.last_seen_at <= func.now() - seconds(idle_s))
        )
    )


async def upsert_user(conn: AsyncConnection, github_id: int, login: str) -> UserRecord:
    """Create the user on first login, or refresh the login name (it can be renamed on GitHub).

    Args:
        conn: Connection inside an open transaction.
        github_id: Stable numeric GitHub user ID.
        login: Current GitHub login.

    Returns:
        The stored user.
    """
    statement = pg_insert(users).values(id=uuid4(), github_id=github_id, login=login)
    statement = statement.on_conflict_do_update(
        index_elements=[users.c.github_id], set_={"login": login, "last_login_at": func.now()}
    ).returning(users)
    row = (await conn.execute(statement)).mappings().one()
    return UserRecord.model_validate(dict(row))


async def insert_session(conn: AsyncConnection, id_hash: str, user_id: UUID, csrf_token: str, absolute_s: int) -> None:
    """Store a new session.

    Args:
        conn: Connection inside an open transaction.
        id_hash: SHA-256 of the session ID; the ID itself is only in the browser's cookie.
        user_id: Owner of the session.
        csrf_token: Token the UI must echo on state-changing requests.
        absolute_s: Seconds until the session ends, however active it is.
    """
    await conn.execute(
        insert(sessions).values(
            id_hash=id_hash, user_id=user_id, csrf_token=csrf_token, expires_at=func.now() + seconds(absolute_s)
        )
    )


async def delete_session(conn: AsyncConnection, id_hash: str) -> None:
    """Remove a session (logout, or replaced by a new login).

    Args:
        conn: Connection inside an open transaction.
        id_hash: SHA-256 of the session ID.
    """
    await conn.execute(delete(sessions).where(sessions.c.id_hash == id_hash))


async def get_session_user(conn: AsyncConnection, id_hash: str, idle_s: int) -> SessionUser | None:
    """Load a live session with its user.

    Args:
        conn: Open connection.
        id_hash: SHA-256 of the session ID from the cookie.
        idle_s: Session idle limit in seconds.

    Returns:
        The session and user, or None when the session is unknown, past its absolute expiry or idle too long.
    """
    query = (
        select(
            sessions.c.id_hash.label("session_hash"),
            sessions.c.csrf_token,
            sessions.c.last_seen_at,
            users.c.id.label("user_id"),
            users.c.github_id,
            users.c.login,
        )
        .join(users, users.c.id == sessions.c.user_id)
        .where(
            sessions.c.id_hash == id_hash,
            sessions.c.expires_at > func.now(),
            sessions.c.last_seen_at > func.now() - seconds(idle_s),
        )
    )
    row = (await conn.execute(query)).mappings().first()
    return SessionUser.model_validate(dict(row)) if row else None


async def touch_session(conn: AsyncConnection, id_hash: str) -> None:
    """Record activity on a session, which keeps it from going idle.

    Args:
        conn: Connection inside an open transaction.
        id_hash: SHA-256 of the session ID.
    """
    await conn.execute(update(sessions).where(sessions.c.id_hash == id_hash).values(last_seen_at=func.now()))
