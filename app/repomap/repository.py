from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Integer,
    PrimaryKeyConstraint,
    String,
    Table,
    Text,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.db import metadata

repo_maps = Table(
    "repo_maps",
    metadata,
    Column("commit_sha", String(40), nullable=False),
    Column("schema_version", Integer, nullable=False),
    Column("config_hash", Text, nullable=False),
    Column("map_json", Text, nullable=False),
    Column("size_bytes", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("commit_sha", "schema_version", "config_hash"),
    CheckConstraint("commit_sha ~ '^[0-9a-f]{40}$'", name="commit_sha_hex"),
    CheckConstraint("size_bytes >= 0", name="size_non_negative"),
)


async def get_cached_map(conn: AsyncConnection, commit_sha: str, schema_version: int, config_hash: str) -> str | None:
    """Load a stored repo map.

    Args:
        conn: Open connection.
        commit_sha: Commit the map was built from.
        schema_version: ``REPO_MAP_SCHEMA_VERSION`` the map was built with.
        config_hash: ``map_config_hash`` of the settings the map was built with.

    Returns:
        The canonical map JSON, or None when no map is stored for this key.
    """
    query = select(repo_maps.c.map_json).where(
        repo_maps.c.commit_sha == commit_sha,
        repo_maps.c.schema_version == schema_version,
        repo_maps.c.config_hash == config_hash,
    )
    return (await conn.execute(query)).scalar_one_or_none()


async def store_map(
    conn: AsyncConnection, commit_sha: str, schema_version: int, config_hash: str, map_json: str
) -> bool:
    """Store a repo map once; a concurrent or repeated store of the same key changes nothing.

    Maps are deterministic (decision 32), so the first stored copy is as good as any later one.

    Args:
        conn: Connection inside an open transaction.
        commit_sha: Commit the map was built from.
        schema_version: ``REPO_MAP_SCHEMA_VERSION`` the map was built with.
        config_hash: ``map_config_hash`` of the settings the map was built with.
        map_json: Canonical JSON from ``dump_repo_map``.

    Returns:
        True when this call inserted the row, False when the key already existed.
    """
    statement = (
        insert(repo_maps)
        .values(
            commit_sha=commit_sha,
            schema_version=schema_version,
            config_hash=config_hash,
            map_json=map_json,
            size_bytes=len(map_json.encode()),
        )
        .on_conflict_do_nothing(index_elements=["commit_sha", "schema_version", "config_hash"])
        .returning(repo_maps.c.commit_sha)
    )
    return (await conn.execute(statement)).first() is not None
