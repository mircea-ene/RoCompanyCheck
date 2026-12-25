import asyncio
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from company_check import db
from company_check.config import Settings
from company_check.details import FIGURES

NOW = datetime(2026, 12, 23, 10, tzinfo=UTC)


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


async def test_init_schema_adds_the_table_of_the_looks_during_an_import(pool):
    """To a database of the released version, which has only the looks for the registry."""
    await pool.execute("DROP TABLE dataset_look")
    await db.save_look(pool, NOW, 1, NOW, db.REGISTRY_LOOK)
    async with pool.acquire() as writer, writer.transaction():
        await writer.execute("INSERT INTO onrc_company VALUES (1, 'J40/1/2000', NULL)")
        await writer.execute("UPDATE onrc_look SET attempt = 2")

        await asyncio.wait_for(db.init_schema(pool), 5)

    assert await db.fetch_look(pool, db.CONTRACTS_LOOK) is None
    assert (await db.fetch_look(pool, db.REGISTRY_LOOK))["attempt"] == 2


async def test_init_schema_adds_the_tables_of_the_balance_sheets_during_an_import(pool):
    """To a database from before them."""
    await pool.execute("DROP TABLE balance_sheet, balance_import")
    async with pool.acquire() as writer, writer.transaction():
        await writer.execute("INSERT INTO onrc_company VALUES (1, 'J40/1/2000', NULL)")

        await asyncio.wait_for(db.init_schema(pool), 5)

    columns = await pool.fetch(
        "SELECT attname, format_type(atttypid, atttypmod) AS kind FROM pg_attribute "
        "WHERE attrelid = to_regclass('balance_sheet') AND attnum > 0 ORDER BY attnum"
    )
    assert [tuple(column) for column in columns] == [
        ("cui", "integer"),
        ("year", "smallint"),
        *((key, "bigint") for key in FIGURES),
        ("caen", "smallint"),
    ]
    assert await pool.fetchval("SELECT count(*) FROM balance_import") == 0
    assert await db.fetch_look(pool, db.BALANCES_LOOK) is None


async def test_init_schema_adds_the_caen_code_to_the_balance_sheets(pool):
    """To a database from before the industries, whose rows stay."""
    await pool.execute("ALTER TABLE balance_sheet DROP COLUMN caen")
    await pool.execute("DROP TABLE industry, caen_name")
    await pool.execute("INSERT INTO balance_sheet (cui, year) VALUES (11, 2023)")

    await db.init_schema(pool)

    assert [tuple(row) for row in await pool.fetch("SELECT cui, caen FROM balance_sheet")] == [(11, None)]
    assert await pool.fetchval("SELECT count(*) FROM industry") == 0
    # Once it is there, an import that writes to the table is not waited for.
    async with pool.acquire() as writer, writer.transaction():
        await writer.execute("DELETE FROM balance_sheet")
        await asyncio.wait_for(db.init_schema(pool), 5)


async def test_the_released_version_finds_only_the_look_for_the_registry(pool):
    """It reads the only row of onrc_look, without asking which, so another there would be taken for its own."""
    later = NOW + timedelta(days=1)
    looks = (db.SANCTIONS_LOOK, db.FUNDS_LOOK, db.CONTRACTS_LOOK, db.REGISTRY_LOOK)
    for look_id in looks:
        await db.save_look(pool, NOW, look_id, later, look_id)

    assert [tuple(row) for row in await pool.fetch("SELECT * FROM onrc_look")] == [(1, NOW, 1, later)]
    for look_id in looks:
        assert tuple(await db.fetch_look(pool, look_id)) == (NOW, look_id, later)


async def test_forget_failed_drops_only_the_reports_in_which_this_source_failed(pool):
    failed = '{"source": "contracts", "status": "failed", "facts": []}'
    reports = {
        1: f'{{"results": [{{"source": "vies", "status": "ok"}}, {failed}]}}',
        2: '{"results": [{"source": "contracts", "status": "not_found"}, {"source": "tenders", "status": "failed"}]}',
        3: '{"results": [{"source": "vies", "status": "failed"}]}',
    }
    for cui, text in reports.items():
        await db.save_report(pool, cui, "en", text, NOW)

    async with pool.acquire() as connection:
        await db.forget_failed(connection, "contracts")

    assert [row["cui"] for row in await pool.fetch("SELECT cui FROM report_cache ORDER BY cui")] == [2, 3]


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
