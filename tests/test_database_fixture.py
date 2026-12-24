"""The database fixtures in conftest.py: they must not show a password or touch another database."""

import os
import subprocess
import sys
from pathlib import Path

import asyncpg
import conftest
import pytest

ROOT = Path(__file__).parents[1]
PASSWORD = "FAKE-pw-4711"
# Nothing listens on port 1.
SERVER = f"postgresql://someone:{PASSWORD}@127.0.0.1:1"


def run_database_tests(*options: str, **environment: str) -> subprocess.CompletedProcess:
    """Run the database tests in their own pytest, showing local variables as `pytest -l` does."""
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_db.py", "-l", "-p", "no:cacheprovider", *options],
        cwd=ROOT,
        env=inherited | environment,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize(
    ("url", "message"),
    [
        (f"{SERVER}/company_check_test", "no test database is reachable"),
        (f"{SERVER}/other_database", "must name the database company_check_test"),
        (f"{SERVER}/company_check", "must name the database company_check_test"),
        (f"{SERVER}/company_check_test_gw0", "must name the database company_check_test"),
        (SERVER, "must name the database company_check_test"),
        (f"{SERVER}x/company_check_test", "no test database is reachable"),
        (f"{SERVER}/company_check_test?unknown=1", "no test database is reachable"),
    ],
    ids=["unreachable", "other", "real", "worker name", "no name", "bad port", "unknown option"],
)
def test_a_bad_database_url_fails_without_showing_the_password(url, message):
    result = run_database_tests(TEST_DATABASE_URL=url)

    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert message in output
    assert PASSWORD not in output


def test_a_failing_setup_does_not_show_the_error(tmp_path, database_arguments):
    (tmp_path / "broken_setup.py").write_text(
        "from company_check import db\n\n"
        "async def init_schema(pool):\n"
        f"    raise ConnectionError('{PASSWORD[:4]}' + '{PASSWORD[4:]}')\n\n"
        "db.init_schema = init_schema\n"
    )

    # With this folder's code: in a worktree, the installed one is that of the main folder.
    path = os.pathsep.join([str(tmp_path), str(ROOT / "src")])
    result = run_database_tests("-p", "broken_setup", PYTHONPATH=path)

    output = result.stdout + result.stderr
    assert "the test database could not be set up (ConnectionError)" in output
    assert PASSWORD not in output


class FakeConnection:
    def __init__(self, server: "FakeServer", database: str) -> None:
        self.server, self.database = server, database

    async def execute(self, statement: str) -> None:
        self.server.statements.append(statement)
        self.server.databases.add(statement.split('"')[1])

    async def fetchval(self, query: str) -> str:
        return self.database

    async def close(self) -> None:
        pass


class FakeServer:
    """Stands for a server that does not have the test database yet."""

    def __init__(self) -> None:
        self.databases = {"postgres"}
        self.statements: list[str] = []
        self.passwords: list[str] = []

    async def connect(self, *, database, password, **arguments) -> FakeConnection:
        self.passwords.append(password() if callable(password) else password)
        if database not in self.databases:
            raise asyncpg.InvalidCatalogNameError
        return FakeConnection(self, database)


@pytest.mark.parametrize(("worker", "name"), [(None, "company_check_test"), ("gw1", "company_check_test_gw1")])
async def test_creates_the_missing_database_named_by_a_url(monkeypatch, worker, name):
    server = FakeServer()
    monkeypatch.setattr(conftest.asyncpg, "connect", server.connect)
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql://someone:p%40ss@db.example:6000/company_check_test")
    if worker:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
    else:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)

    arguments = await conftest._prepare_database()

    assert server.statements == [f'CREATE DATABASE "{name}"']
    assert set(server.passwords) == {"p@ss"}
    assert arguments["database"] == name
    assert (arguments["host"], arguments["port"], arguments["user"]) == ("db.example", 6000, "someone")
    assert "p@ss" not in repr(arguments) and "p%40ss" not in repr(arguments)
