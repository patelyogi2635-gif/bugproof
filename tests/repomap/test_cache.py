import asyncio
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.db import transaction
from app.repomap.controller import MAP_CONFIG_FIELDS, RENDER_ONLY_FIELDS, map_config_hash
from app.repomap.repository import get_cached_map, repo_maps, store_map

SHA = "b" * 40
MAP_JSON = '{"schema_version": 1}\n'


def build(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(_env_file=None, workspace_root=tmp_path / "ws", **overrides)


def test_every_repomap_setting_is_classified() -> None:
    names = {name for name in Settings.model_fields if name.startswith("repomap_")}
    assert names == set(MAP_CONFIG_FIELDS) | set(RENDER_ONLY_FIELDS)
    assert not set(MAP_CONFIG_FIELDS) & set(RENDER_ONLY_FIELDS)


def test_config_hash_is_stable_and_short(tmp_path: Path) -> None:
    first = map_config_hash(build(tmp_path))
    assert first == map_config_hash(build(tmp_path / "other"))
    assert len(first) == 16 and all(char in "0123456789abcdef" for char in first)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("repomap_weight_complexity", 0.5),
        ("repomap_max_hotspots", 5),
        ("repomap_skip_dirs", ("vendor",)),
        ("repomap_max_file_bytes", 1024),
    ],
)
def test_map_settings_change_the_hash(tmp_path: Path, name: str, value: object) -> None:
    assert map_config_hash(build(tmp_path, **{name: value})) != map_config_hash(build(tmp_path))


@pytest.mark.parametrize(
    ("name", "value"),
    [("repomap_token_budget", 99), ("repomap_chars_per_token", 4.0), ("worker_max_jobs", 7), ("log_level", "DEBUG")],
)
def test_other_settings_keep_the_hash(tmp_path: Path, name: str, value: object) -> None:
    assert map_config_hash(build(tmp_path, **{name: value})) == map_config_hash(build(tmp_path))


async def test_store_then_get(db_engine: AsyncEngine, settings: Settings) -> None:
    async with transaction(db_engine, settings) as conn:
        assert await get_cached_map(conn, SHA, 1, "h1") is None
        assert await store_map(conn, SHA, 1, "h1", MAP_JSON) is True
    async with transaction(db_engine, settings) as conn:
        assert await get_cached_map(conn, SHA, 1, "h1") == MAP_JSON
        assert await get_cached_map(conn, SHA, 2, "h1") is None
        assert await get_cached_map(conn, SHA, 1, "h2") is None
        assert await store_map(conn, SHA, 1, "h1", "different") is False
        assert await get_cached_map(conn, SHA, 1, "h1") == MAP_JSON


async def test_concurrent_stores_of_one_key_keep_one_row(db_engine: AsyncEngine, settings: Settings) -> None:
    async def store() -> bool:
        async with transaction(db_engine, settings) as conn:
            return await store_map(conn, SHA, 1, "h1", MAP_JSON)

    results = await asyncio.gather(*(store() for _ in range(8)))
    assert results.count(True) == 1
    async with db_engine.connect() as conn:
        assert (await conn.execute(select(func.count()).select_from(repo_maps))).scalar_one() == 1
