"""Database fixtures. Tests use their own database, never the real one."""

import asyncio
import logging
import os
from urllib.parse import parse_qsl, unquote, urlsplit

import asyncpg
import pytest
from fakes import claude, clock, deps, sources  # noqa: F401 - fixtures for the report, watch and bot tests

from company_check import db
from company_check.config import Settings

_TEST_DATABASE = "company_check_test"
_TABLES = (
    "onrc_company, onrc_name, onrc_representative, onrc_status_name, onrc_import, onrc_look, dataset_look, "
    "seap_contract, seap_import, eu_project, eu_project_import, sanctioned_name, sanctions_import, "
    "balance_sheet, balance_import, industry, caen_name, report_cache, daily_checks, watch, user_lang"
)
# The query options of TEST_DATABASE_URL that are understood, and the asyncpg arguments they set.
_URL_OPTIONS = {
    "host": "host",
    "port": "port",
    "user": "user",
    "password": "password",
    "dbname": "database",
    "sslmode": "ssl",
}


class _Refused(Exception):
    """The settings name a database that the tests must not change."""


class _Password:
    """asyncpg calls this for the password. Tracebacks and `pytest -l` show only the masked form."""

    def __init__(self, value: str) -> None:
        self._value = value

    def __call__(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "'**********'"


def _url_arguments(url: str) -> dict:
    """Split a database URL, so that the URL itself, with its password, goes no further."""
    parts = urlsplit(url)
    if parts.scheme not in ("postgresql", "postgres"):
        raise ValueError("not a Postgres URL")
    arguments = {
        "host": parts.hostname,
        "port": parts.port,
        "user": parts.username and unquote(parts.username),
        "password": parts.password and unquote(parts.password),
        "database": unquote(parts.path.removeprefix("/")),
    }
    for option, value in parse_qsl(parts.query, strict_parsing=True) if parts.query else []:
        arguments[_URL_OPTIONS[option]] = value
    return {name: value for name, value in arguments.items() if value not in (None, "")}


def _connection_arguments() -> dict:
    if os.environ.get("TEST_DATABASE_URL"):
        arguments = _url_arguments(os.environ["TEST_DATABASE_URL"])
    else:
        settings = Settings()
        arguments = {
            "host": settings.postgres_host,
            "port": settings.postgres_port,
            "user": settings.postgres_user,
            "password": settings.postgres_password.get_secret_value(),
            "database": _TEST_DATABASE,
        }
    if "password" in arguments:
        arguments["password"] = _Password(arguments["password"])
    return arguments


async def _create_if_missing(arguments: dict) -> str:
    """Make sure the database in `arguments` exists, and return the name the server gives it."""
    try:
        connection = await asyncpg.connect(**arguments, timeout=5)
    except asyncpg.InvalidCatalogNameError:
        maintenance = await asyncpg.connect(**arguments | {"database": "postgres"}, timeout=5)
        try:
            await maintenance.execute(f'CREATE DATABASE "{arguments["database"]}"')
        finally:
            await maintenance.close()
        connection = await asyncpg.connect(**arguments, timeout=5)
    try:
        return await connection.fetchval("SELECT current_database()")
    finally:
        await connection.close()


async def _prepare_database() -> dict:
    arguments = _connection_arguments()
    # The tests drop tables, so only the database meant for them will do.
    if arguments.get("database") != _TEST_DATABASE:
        raise _Refused
    # Parallel pytest-xdist workers each get their own database.
    if worker := os.environ.get("PYTEST_XDIST_WORKER"):
        arguments["database"] = f"{_TEST_DATABASE}_{worker}"
    if await _create_if_missing(arguments) != arguments["database"]:
        raise _Refused
    return arguments


@pytest.fixture(autouse=True)
def own_log_handlers():
    """Take away the handler that a command added, which writes to this test's output."""
    yield
    root = logging.getLogger()
    for handler in [handler for handler in root.handlers if type(handler) is logging.StreamHandler]:
        root.removeHandler(handler)


@pytest.fixture(scope="session")
def database_arguments() -> dict:
    refused = False
    # No setup error may reach pytest: its traceback and message could show the password.
    try:
        return asyncio.run(_prepare_database())
    except _Refused:
        refused, reason = True, f"TEST_DATABASE_URL must name the database {_TEST_DATABASE}"
    except Exception as error:
        reason = f"no test database is reachable ({type(error).__name__})"
    # Outside the handler, so that pytest does not print the original error.
    if refused or os.environ.get("TEST_DATABASE_URL"):
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


@pytest.fixture
async def pool(database_arguments):
    """A pool on a test database with empty tables."""
    pool = reason = None
    try:
        pool = await asyncpg.create_pool(**database_arguments, min_size=1, max_size=4)
        await pool.execute(f"DROP TABLE IF EXISTS {_TABLES}")
        await db.init_schema(pool)
    except Exception as error:
        reason = f"the test database could not be set up ({type(error).__name__})"
    if reason:
        if pool:
            pool.terminate()
        pytest.fail(reason, pytrace=False)
    try:
        yield pool
    finally:
        await pool.close()
