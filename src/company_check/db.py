"""Postgres connection pool and tables."""

import json
from datetime import date, datetime

import asyncpg

from company_check.config import Settings

# Advisory locks, any fixed numbers that differ: they keep two processes from creating the tables at once, and two
# imports of the same dataset apart.
_SCHEMA_LOCK = 7_301_001
REGISTRY_LOCK, CONTRACTS_LOCK, FUNDS_LOCK, SANCTIONS_LOCK = 7_301_002, 7_301_003, 7_301_004, 7_301_005
BALANCES_LOCK = 7_301_006

# Which look for new files is whose. They are stored, so they must never change.
REGISTRY_LOOK, CONTRACTS_LOOK, FUNDS_LOOK, SANCTIONS_LOOK = 1, 2, 3, 4
BALANCES_LOOK = 5
# The one look that is made at once because the stored balance sheets are of an earlier version.
BALANCES_UPGRADE_LOOK = 6

# What finds companies by name. An import builds them on a new table, which then takes the place of the old one.
NAME_INDEXES = {
    "onrc_name_search_idx": "btree (struck_off, search)",
    "onrc_name_trgm_idx": "gin (search gin_trgm_ops)",
}


def _create_index(name: str, table: str, definition: str) -> str:
    return f"""
DO $$
BEGIN
    IF to_regclass('{name}') IS NULL THEN
        CREATE INDEX {name} ON {table} USING {definition};
    END IF;
END
$$;
"""


_EXTENSION = "CREATE EXTENSION IF NOT EXISTS pg_trgm"

_SCHEMA = f"""
-- Trade registry (ONRC): legal entities only, without addresses other than the county.
CREATE TABLE IF NOT EXISTS onrc_company (cui bigint NOT NULL, reg_no text NOT NULL, status_code integer);
-- Create an index only after checking that it is missing, here and for later tables: CREATE INDEX IF NOT EXISTS
-- locks the table even when the index exists, so it would wait for a running import to finish.
{_create_index("onrc_company_cui_idx", "onrc_company", "btree (cui)")}
-- `shared`: the number stands for more than one company in the file, so nothing can be told from it and its row has no
-- status. Null in rows from before the column. ALTER TABLE locks the table even when there is nothing to add.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_attribute
        WHERE attrelid = to_regclass('onrc_company') AND attname = 'shared' AND NOT attisdropped
    ) THEN
        ALTER TABLE onrc_company ADD COLUMN shared boolean;
    END IF;
    -- The abbreviation of the county of the registered office, '' if the file has none that is known. Null in rows
    -- from before the column.
    IF NOT EXISTS (
        SELECT FROM pg_attribute
        WHERE attrelid = to_regclass('onrc_company') AND attname = 'county' AND NOT attisdropped
    ) THEN
        ALTER TABLE onrc_company ADD COLUMN county text;
    END IF;
END
$$;
-- Each name of each company that can be checked. `search` is what names.search_name makes of it, with a space before
-- and after. Compared byte by byte, so that an index on it can find what a name starts with.
-- `struck_off`: the company is struck off, and not only one of its registrations.
CREATE TABLE IF NOT EXISTS onrc_name (
    cui bigint NOT NULL, name text NOT NULL, search text COLLATE "C" NOT NULL, struck_off boolean NOT NULL
);
{"".join(_create_index(name, "onrc_name", definition) for name, definition in NAME_INDEXES.items())}
-- The legal representatives of the companies: names of people, never to be logged. No constraint may be added that
-- can fail on a row, because Postgres quotes the row in the error.
CREATE TABLE IF NOT EXISTS onrc_representative (cui bigint NOT NULL, name text NOT NULL, role text NOT NULL);
{_create_index("onrc_representative_cui_idx", "onrc_representative", "btree (cui)")}
CREATE TABLE IF NOT EXISTS onrc_status_name (code integer NOT NULL, name text NOT NULL);
-- One row: what is in the tables above. The names and representatives are empty after an import from before them.
CREATE TABLE IF NOT EXISTS onrc_import (
    file_date date NOT NULL, dataset_url text NOT NULL, imported_at timestamptz NOT NULL
);
-- Public contracts (SEAP), one row for each contract and winner with a Romanian CUI. `value` is in lei and must not be
-- added up: partners each have the full value, and a `framework` states a maximum that its `call_off`s repeat.
CREATE TABLE IF NOT EXISTS seap_contract (
    cui bigint NOT NULL, buyer_cui bigint NOT NULL, buyer text NOT NULL, number text NOT NULL, signed date NOT NULL,
    kind text NOT NULL, value bigint, notice text NOT NULL, subject text NOT NULL
);
{_create_index("seap_contract_cui_idx", "seap_contract", "btree (cui)")}
-- One row: the quarters, such as 2026-Q3, in the table above, and those that are missing or incomplete. `resources`
-- are the files: the quarter, the id and the time of the last change of each, with spaces between them.
CREATE TABLE IF NOT EXISTS seap_import (
    first_quarter text NOT NULL, last_quarter text NOT NULL, dataset_url text NOT NULL,
    imported_at timestamptz NOT NULL, missing text[] NOT NULL, resources text[] NOT NULL
);
-- EU-funded projects, one row for each project and beneficiary, and only of beneficiaries whose name is that of a legal
-- entity in onrc_name, so that no names of people are here. `search` is the name as in onrc_name, and `form` the legal
-- form that the list gives, such as SRL, or '' if none. `value` is in lei.
CREATE TABLE IF NOT EXISTS eu_project (
    search text COLLATE "C" NOT NULL, form text NOT NULL, programme text NOT NULL, title text NOT NULL, value bigint,
    stage text NOT NULL, started date
);
{_create_index("eu_project_search_idx", "eu_project", "btree (search)")}
-- One row for each programme with a list: its file, with the time of its last change, and the date that the
-- publisher gives it, null if the file could not be read. `registry_date` is that of the names used.
CREATE TABLE IF NOT EXISTS eu_project_import (
    programme text NOT NULL, file_date date, resource text NOT NULL, dataset_url text NOT NULL,
    imported_at timestamptz NOT NULL, registry_date date NOT NULL
);
-- The EU sanctions list: each name of an organisation on it, as names.search_name makes it, and the EU reference number
-- of the organisation. The names of people on the list must never be stored.
CREATE TABLE IF NOT EXISTS sanctioned_name (search text COLLATE "C" NOT NULL, reference text NOT NULL);
{_create_index("sanctioned_name_search_idx", "sanctioned_name", "btree (search)")}
-- One row: the date that the list above gives itself, and when it was last the same as the official one.
CREATE TABLE IF NOT EXISTS sanctions_import (
    file_date date NOT NULL, imported_at timestamptz NOT NULL, checked_at timestamptz NOT NULL
);
-- The balance sheets of the yearly files, one row for each company and year. The figures are in lei, but `employees` is
-- a number of people. Null: blank or zero in the file.
CREATE TABLE IF NOT EXISTS balance_sheet (
    cui integer, year smallint, net_revenue bigint, total_income bigint, total_expenses bigint, net_profit bigint,
    net_loss bigint, fixed_assets bigint, current_assets bigint, inventories bigint, receivables bigint, cash bigint,
    total_equity bigint, total_debt bigint, employees bigint, caen smallint, PRIMARY KEY (cui, year)
);
-- The code of the company's activity, CAEN, null if the file has none. Added after the table.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_attribute
        WHERE attrelid = to_regclass('balance_sheet') AND attname = 'caen' AND NOT attisdropped
    ) THEN
        ALTER TABLE balance_sheet ADD COLUMN caen smallint;
    END IF;
END
$$;
-- The quartiles of each measure for the companies of an industry. `caen` is the four digits of a code, or the first
-- three or two, for the codes under them; only groups with enough companies are here. In thousandths, but
-- revenue_per_employee in lei.
CREATE TABLE IF NOT EXISTS industry (
    year smallint, caen text, measure text, companies integer NOT NULL, low bigint NOT NULL, middle bigint NOT NULL,
    high bigint NOT NULL, PRIMARY KEY (year, caen, measure)
);
-- The names of the activities with a code of four digits, from the trade registry.
CREATE TABLE IF NOT EXISTS caen_name (caen smallint PRIMARY KEY, name text NOT NULL);
-- One row: the years in the table above. `resources` are the files: the year, the kind, the id and the time of the last
-- change of each, with spaces between them.
CREATE TABLE IF NOT EXISTS balance_import (
    years smallint[] NOT NULL, resources text[] NOT NULL, imported_at timestamptz NOT NULL
);
-- One row: when the bot last looked for a new registry file, which attempt of that day it was, and when it looks next.
-- An earlier version reads the row without asking which, so the looks for other datasets must not be here.
CREATE TABLE IF NOT EXISTS onrc_look (
    id integer PRIMARY KEY, looked_at timestamptz NOT NULL, attempt integer NOT NULL, next_at timestamptz NOT NULL
);
-- The same for the other datasets, one row for each: 2 the public contracts, 3 the EU-funded projects, 4 the EU
-- sanctions list and 5 the balance sheets.
CREATE TABLE IF NOT EXISTS dataset_look (
    id integer PRIMARY KEY, looked_at timestamptz NOT NULL, attempt integer NOT NULL, next_at timestamptz NOT NULL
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


class SchemaError(Exception):
    """The tables cannot be created. The message is safe to log."""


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
        try:
            await connection.execute(_EXTENSION)
        except (asyncpg.InsufficientPrivilegeError, asyncpg.FeatureNotSupportedError) as error:
            raise SchemaError(
                "the Postgres extension pg_trgm, which finds companies by name, could not be added: the database user "
                "must own the database, or an administrator must run CREATE EXTENSION pg_trgm in it"
            ) from error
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


async def forget_failed(connection: asyncpg.Connection, source: str) -> None:
    """Drop the stored reports in which this source failed, at the end of the first import of its data.

    Until then every report says that the source could not be checked. This must come last in the import, to leave as
    little time as possible: a report saved from here to the commit says so until it is no longer fresh.
    """
    lacking = {"results": [{"source": source, "status": "failed"}]}
    await connection.execute("DELETE FROM report_cache WHERE report @> $1::jsonb", json.dumps(lacking))


async def forget_not_compared(connection: asyncpg.Connection) -> None:
    """Drop the stored reports that found no industry data imported, at the end of an import of the balance sheets.

    As with `forget_failed`, this must come last in the import.
    """
    lacking = {"comparison": {"status": "not_imported"}}
    await connection.execute("DELETE FROM report_cache WHERE report @> $1::jsonb", json.dumps(lacking))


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


def _look_table(look_id: int) -> str:
    return "onrc_look" if look_id == REGISTRY_LOOK else "dataset_look"


async def fetch_look(pool: asyncpg.Pool, look_id: int) -> asyncpg.Record | None:
    return await pool.fetchrow(f"SELECT looked_at, attempt, next_at FROM {_look_table(look_id)} WHERE id = $1", look_id)


async def save_look(pool: asyncpg.Pool, looked_at: datetime, attempt: int, next_at: datetime, look_id: int) -> None:
    await pool.execute(
        f"""
        INSERT INTO {_look_table(look_id)} VALUES ($4, $1, $2, $3)
        ON CONFLICT (id) DO UPDATE SET looked_at = excluded.looked_at, attempt = excluded.attempt,
            next_at = excluded.next_at
        """,
        looked_at,
        attempt,
        next_at,
        look_id,
    )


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
