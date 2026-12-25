import asyncio

import asyncpg
import pytest

from company_check import db
from company_check.config import Settings


async def test_create_pool_connects_with_the_settings(monkeypatch):
    seen = {}

    async def fake_create_pool(**arguments):
        seen.update(arguments)
        return "pool"

    monkeypatch.setattr(db.asyncpg, "create_pool", fake_create_pool)
    settings = Settings(_env_file=None, telegram_bot_token="t", postgres_password="secret", postgres_port=6000)

    assert await db.create_pool(settings) == "pool"
    assert seen["password"] == "secret"
    assert (seen["host"], seen["port"], seen["user"], seen["database"]) == (
        settings.postgres_host,
        6000,
        settings.postgres_user,
        settings.postgres_db,
    )


async def test_init_schema_can_run_again_and_concurrently(pool):
    await asyncio.gather(db.init_schema(pool), db.init_schema(pool), db.init_schema(pool))

    assert await pool.fetchval("SELECT count(*) FROM onrc_import") == 0


async def test_init_schema_does_not_wait_for_a_writer(pool):
    """A running import holds row locks for minutes; a second import or a restarting bot must not queue behind it."""
    async with pool.acquire() as writer, writer.transaction():
        await writer.execute("INSERT INTO onrc_company VALUES (1, 'J40/1/2000', NULL)")

        await asyncio.wait_for(db.init_schema(pool), 5)


@pytest.mark.parametrize(
    "index",
    [
        "onrc_company_cui_idx",
        "onrc_name_search_idx",
        "onrc_name_trgm_idx",
        "onrc_representative_cui_idx",
        "eu_project_search_idx",
        "sanctioned_name_search_idx",
    ],
)
async def test_init_schema_restores_a_missing_index(pool, index):
    await pool.execute(f"DROP INDEX {index}")

    await db.init_schema(pool)

    assert await pool.fetchval("SELECT to_regclass($1) IS NOT NULL", index)


async def test_init_schema_says_when_it_may_not_add_the_extension(pool, database_arguments):
    await pool.execute("DROP EXTENSION pg_trgm CASCADE")
    # A role that every server has, and that may not create anything.
    limited = await asyncpg.create_pool(
        **database_arguments, min_size=1, max_size=1, server_settings={"role": "pg_monitor"}
    )
    try:
        with pytest.raises(db.SchemaError, match="pg_trgm"):
            await db.init_schema(limited)
    finally:
        await limited.close()
