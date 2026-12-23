import asyncio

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


async def test_init_schema_restores_a_missing_index(pool):
    await pool.execute("DROP INDEX onrc_company_cui_idx")

    await db.init_schema(pool)

    assert await pool.fetchval("SELECT to_regclass('onrc_company_cui_idx') IS NOT NULL")
