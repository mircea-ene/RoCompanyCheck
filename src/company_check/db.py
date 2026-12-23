"""Postgres connection pool and tables."""

from datetime import date, datetime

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
-- The last report on each company, in each language.
CREATE TABLE IF NOT EXISTS report_cache (
    cui bigint NOT NULL, lang text NOT NULL, report jsonb NOT NULL, created_at timestamptz NOT NULL,
    PRIMARY KEY (cui, lang)
);
-- How many new checks were made on each day.
CREATE TABLE IF NOT EXISTS daily_checks (day date PRIMARY KEY, used integer NOT NULL);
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


async def fetch_report(pool: asyncpg.Pool, cui: int, lang: str) -> str | None:
    """The stored report as JSON."""
    return await pool.fetchval("SELECT report FROM report_cache WHERE cui = $1 AND lang = $2", cui, lang)


async def save_report(pool: asyncpg.Pool, cui: int, lang: str, report: str, created_at: datetime) -> None:
    await pool.execute(
        """
        INSERT INTO report_cache (cui, lang, report, created_at) VALUES ($1, $2, $3, $4)
        ON CONFLICT (cui, lang) DO UPDATE SET report = excluded.report, created_at = excluded.created_at
        """,
        cui,
        lang,
        report,
        created_at,
    )


async def count_check(pool: asyncpg.Pool, day: date, limit: int) -> bool:
    """Count one more check on `day`, unless that would pass `limit`. Return whether it was counted."""
    # One statement, so that checks at the same time cannot pass the limit together.
    used = await pool.fetchval(
        """
        INSERT INTO daily_checks AS d (day, used) SELECT $1::date, 1 WHERE $2::int > 0
        ON CONFLICT (day) DO UPDATE SET used = d.used + 1 WHERE d.used < $2
        RETURNING used
        """,
        day,
        limit,
    )
    return used is not None
