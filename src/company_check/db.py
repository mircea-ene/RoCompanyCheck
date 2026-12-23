"""Postgres connection pool and tables."""

import asyncpg

from company_check.config import Settings

# Any fixed number: it keeps two processes from creating the tables at once.
_SCHEMA_LOCK = 7_301_001

_SCHEMA = """
-- Trade registry (ONRC): legal entities only, without names, addresses or people.
CREATE TABLE IF NOT EXISTS onrc_company (cui bigint NOT NULL, reg_no text NOT NULL, status_code integer);
-- Create an index only after checking that it is missing, here and for later tables: CREATE INDEX IF NOT EXISTS
-- locks the table even when the index exists, so it would wait for a running import to finish.
DO $$
BEGIN
    IF to_regclass('onrc_company_cui_idx') IS NULL THEN
        CREATE INDEX onrc_company_cui_idx ON onrc_company (cui);
    END IF;
END
$$;
CREATE TABLE IF NOT EXISTS onrc_status_name (code integer NOT NULL, name text NOT NULL);
-- One row: what is in the two tables above.
CREATE TABLE IF NOT EXISTS onrc_import (
    file_date date NOT NULL, dataset_url text NOT NULL, imported_at timestamptz NOT NULL
);
"""


async def create_pool(settings: Settings) -> asyncpg.Pool:
    return await asyncpg.create_pool(
        host=settings.postgres_host,
        port=settings.postgres_port,
        user=settings.postgres_user,
        password=settings.postgres_password.get_secret_value(),
        database=settings.postgres_db,
        min_size=1,
        max_size=5,
    )


async def init_schema(pool: asyncpg.Pool) -> None:
    """Create the missing tables."""
    async with pool.acquire() as connection, connection.transaction():
        await connection.execute("SELECT pg_advisory_xact_lock($1)", _SCHEMA_LOCK)
        await connection.execute(_SCHEMA)
