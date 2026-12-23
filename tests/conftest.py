"""Database fixtures. Tests use their own database, never the real one."""

import asyncio
import os

import asyncpg
import pytest
from pydantic import ValidationError

from company_check import db
from company_check.config import Settings

_TEST_DATABASE = "company_check_test"
_REAL_DATABASE = "company_check"
_TABLES = "onrc_company, onrc_status_name, onrc_import"


def _connection_arguments() -> dict:
    if url := os.environ.get("TEST_DATABASE_URL"):
        return {"dsn": url}
    settings = Settings()
    return {
        "host": settings.postgres_host,
        "port": settings.postgres_port,
        "user": settings.postgres_user,
        "password": settings.postgres_password.get_secret_value(),
        "database": _TEST_DATABASE,
    }


async def _create_if_missing(arguments: dict, name: str | None) -> str:
    """Make sure the database `name` (by default the one in `arguments`) exists, and return its name."""
    try:
        connection = await asyncpg.connect(**arguments | ({"database": name} if name else {}), timeout=5)
    except asyncpg.InvalidCatalogNameError:
        maintenance = await asyncpg.connect(**arguments | {"database": "postgres"}, timeout=5)
        try:
            name = name or arguments["database"]
            await maintenance.execute(f'CREATE DATABASE "{name}"')
        finally:
            await maintenance.close()
        return name
    try:
        return await connection.fetchval("SELECT current_database()")
    finally:
        await connection.close()


async def _prepare_database() -> dict:
    arguments = _connection_arguments()
    name = await _create_if_missing(arguments, None)
    if name == _REAL_DATABASE:
        pytest.fail("TEST_DATABASE_URL points at the real database")
    # Parallel pytest-xdist workers each get their own database.
    if worker := os.environ.get("PYTEST_XDIST_WORKER"):
        name = await _create_if_missing(arguments, f"{name}_{worker}")
    return arguments | {"database": name}


@pytest.fixture(scope="session")
def database_arguments() -> dict:
    try:
        return asyncio.run(_prepare_database())
    except (ValidationError, OSError, ValueError, asyncpg.PostgresError, asyncpg.InterfaceError) as error:
        # Only the kind of error: its message could quote the connection string.
        reason = f"no test database is reachable ({type(error).__name__})"
    # Outside the handler, so that pytest does not print the original error.
    if os.environ.get("TEST_DATABASE_URL"):
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


@pytest.fixture
async def pool(database_arguments):
    """A pool on a test database with empty tables."""
    async with asyncpg.create_pool(**database_arguments, min_size=1, max_size=4) as pool:
        await pool.execute(f"DROP TABLE IF EXISTS {_TABLES}")
        await db.init_schema(pool)
        yield pool
