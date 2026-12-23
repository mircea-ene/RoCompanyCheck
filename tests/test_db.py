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
