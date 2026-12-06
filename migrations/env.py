import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.core.db import load_all_tables, require_database_url
from app.core.errors import AppError

metadata = load_all_tables()

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def resolve_database_url() -> str:
    """Pick the database URL: one passed in by tests, otherwise ``BUGPROOF_DATABASE_URL``.

    Returns:
        Database URL. Never printed: it contains the password.

    Raises:
        SystemExit: With a clear message when no URL is configured.
    """
    url = config.attributes.get("database_url")
    if url:
        return url
    try:
        return require_database_url(Settings())
    except AppError as exc:
        raise SystemExit(f"alembic: {exc.message}") from exc


def run_migrations_offline() -> None:
    """Print the migration SQL instead of running it (``alembic upgrade head --sql``)."""
    context.configure(url=resolve_database_url(), target_metadata=metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run the migrations on an open connection, all in one transaction.

    Args:
        connection: Sync-style connection handed over by ``run_sync``.
    """
    context.configure(connection=connection, target_metadata=metadata, transaction_per_migration=False)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Connect with asyncpg and run the migrations. ``lock_timeout`` stops a migration from waiting forever
    behind a long transaction while every other query queues up behind the migration."""
    settings = Settings()
    engine = create_async_engine(
        resolve_database_url(),
        poolclass=NullPool,
        connect_args={
            "timeout": settings.db_connect_timeout_s,
            "server_settings": {
                "application_name": "bugproof-migrations",
                "lock_timeout": str(settings.db_migration_lock_timeout_ms),
            },
        },
    )
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
