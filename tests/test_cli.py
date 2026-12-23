import logging
from datetime import date

import pytest

from company_check import cli


class FakePool:
    closed = False

    async def close(self):
        self.closed = True


@pytest.fixture
def fakes(monkeypatch):
    pool = FakePool()
    calls = {"pool": pool}

    async def create_pool(settings):
        return pool

    async def init_schema(pool):
        calls["schema"] = True

    async def import_latest(pool, client, force=False):
        calls["force"] = force
        if error := calls.get("error"):
            raise error
        return date(2026, 12, 3)

    monkeypatch.setattr(cli, "Settings", lambda: None)
    monkeypatch.setattr(cli, "create_pool", create_pool)
    monkeypatch.setattr(cli, "init_schema", init_schema)
    monkeypatch.setattr(cli, "import_latest", import_latest)
    return calls


@pytest.mark.parametrize(("argv", "force"), [(["import-onrc"], False), (["import-onrc", "--force"], True)])
def test_import_onrc(fakes, argv, force):
    cli.main(argv)

    assert (fakes["schema"], fakes["force"], fakes["pool"].closed) == (True, force, True)


@pytest.mark.parametrize(
    ("error", "logged"),
    [
        (cli.ImportFailedError("another registry import is running"), "another registry import is running"),
        (OSError("postgresql://user:hunter2@host"), "OSError"),
    ],
)
def test_import_onrc_failure_exits_non_zero_without_leaking(fakes, caplog, error, logged):
    caplog.set_level(logging.INFO)
    fakes["error"] = error

    with pytest.raises(SystemExit) as exit_info:
        cli.main(["import-onrc"])

    assert exit_info.value.code == 1
    assert logged in caplog.text
    assert "hunter2" not in caplog.text
    assert fakes["pool"].closed


def test_without_a_command_prints_help(capsys):
    cli.main([])

    assert "import-onrc" in capsys.readouterr().out
