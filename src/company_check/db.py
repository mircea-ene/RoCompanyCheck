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
-- The language an allowed user chose.
CREATE TABLE IF NOT EXISTS user_lang (user_id bigint PRIMARY KEY, lang text NOT NULL);
-- Who is told about changes at which company. `baseline` is the watch's own copy of the report the user knows:
-- the cache is overwritten by ordinary checks. `gone`: the user was told that ANAF no longer knows the company.
-- `memory`: every court case the watch has seen, and how well each source is checked, as watch.py keeps them. Null
-- until the first check, and in rows from before the column: it is then worked out from the baseline.
CREATE TABLE IF NOT EXISTS watch (
    user_id bigint NOT NULL, cui bigint NOT NULL, lang text NOT NULL, baseline jsonb NOT NULL,
    created_at timestamptz NOT NULL, checked_at timestamptz NOT NULL, gone boolean NOT NULL DEFAULT false,
    PRIMARY KEY (user_id, cui)
);
-- Added after the table: ALTER TABLE locks it even when there is nothing to add, so look first.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_attribute WHERE attrelid = to_regclass('watch') AND attname = 'memory' AND NOT attisdropped
    ) THEN
        ALTER TABLE watch ADD COLUMN memory jsonb;
    END IF;
END
$$;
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


async def fetch_lang(pool: asyncpg.Pool, user_id: int) -> str | None:
    return await pool.fetchval("SELECT lang FROM user_lang WHERE user_id = $1", user_id)


async def save_lang(pool: asyncpg.Pool, user_id: int, lang: str) -> None:
    await pool.execute(
        "INSERT INTO user_lang VALUES ($1, $2) ON CONFLICT (user_id) DO UPDATE SET lang = excluded.lang", user_id, lang
    )


async def save_watch(pool: asyncpg.Pool, user_id: int, cui: int, lang: str, baseline: str, now: datetime) -> None:
    """Start watching. A watch that is already there keeps its baseline, so that nothing untold is lost."""
    await pool.execute(
        """
        INSERT INTO watch (user_id, cui, lang, baseline, created_at, checked_at) VALUES ($1, $2, $3, $4, $5, $5)
        ON CONFLICT (user_id, cui) DO UPDATE SET lang = excluded.lang
        """,
        user_id,
        cui,
        lang,
        baseline,
        now,
    )


async def set_watch_lang(pool: asyncpg.Pool, user_id: int, cui: int, lang: str) -> bool:
    """Write to a watcher in this language from now on. Return whether the user watches the company."""
    status = await pool.execute("UPDATE watch SET lang = $3 WHERE user_id = $1 AND cui = $2", user_id, cui, lang)
    return status != "UPDATE 0"


async def delete_watch(pool: asyncpg.Pool, user_id: int, cui: int) -> None:
    await pool.execute("DELETE FROM watch WHERE user_id = $1 AND cui = $2", user_id, cui)


async def delete_watches(pool: asyncpg.Pool, user_id: int) -> None:
    await pool.execute("DELETE FROM watch WHERE user_id = $1", user_id)


async def is_watched(pool: asyncpg.Pool, user_id: int, cui: int) -> bool:
    return await pool.fetchval("SELECT EXISTS (SELECT FROM watch WHERE user_id = $1 AND cui = $2)", user_id, cui)


async def fetch_watches(pool: asyncpg.Pool, user_id: int) -> list[asyncpg.Record]:
    return await pool.fetch("SELECT cui, baseline FROM watch WHERE user_id = $1 ORDER BY created_at, cui", user_id)


async def fetch_due(pool: asyncpg.Pool, before: datetime, user_ids: list[int]) -> list[asyncpg.Record]:
    """The companies and languages with a watch of these users not checked since `before`, the longest waiting first."""
    return await pool.fetch(
        """
        SELECT cui, lang FROM watch WHERE checked_at < $1 AND user_id = ANY($2::bigint[])
        GROUP BY cui, lang ORDER BY min(checked_at), cui, lang
        """,
        before,
        user_ids,
    )


async def fetch_due_watchers(
    pool: asyncpg.Pool, cui: int, lang: str, before: datetime, user_ids: list[int]
) -> list[asyncpg.Record]:
    return await pool.fetch(
        """
        SELECT user_id, baseline, created_at, gone, memory FROM watch
        WHERE cui = $1 AND lang = $2 AND checked_at < $3 AND user_id = ANY($4::bigint[]) ORDER BY user_id
        """,
        cui,
        lang,
        before,
        user_ids,
    )


async def mark_checked(
    pool: asyncpg.Pool,
    user_id: int,
    cui: int,
    created_at: datetime,
    now: datetime | None,
    baseline: str | None = None,
    gone: bool | None = None,
    memory: str | None = None,
) -> None:
    """Record a check of a watch, and what changed with it. A watch removed and started meanwhile is left as it is.

    Without `now`, the watch was not checked and stays due.
    """
    await pool.execute(
        """
        UPDATE watch SET checked_at = coalesce($4, checked_at), baseline = coalesce($5::jsonb, baseline),
            gone = coalesce($6, gone), memory = coalesce($7::jsonb, memory)
        WHERE user_id = $1 AND cui = $2 AND created_at = $3
        """,
        user_id,
        cui,
        created_at,
        now,
        baseline,
        gone,
        memory,
    )
