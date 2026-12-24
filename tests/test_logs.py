"""What reaches the log, in both formats: never a token, nor the text of an error."""

import asyncio
import json
import logging
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from fakes import TOKEN

from company_check import cli, messages
from company_check.logs import configure, kind_of
from company_check.sources.onrc import ImportFailedError

SECRET = "PERSOANA SECRETA"
FORMATS = pytest.mark.parametrize("log_format", ["text", "json"])


@pytest.fixture(autouse=True)
def levels():
    """Leave the levels as they were."""
    names = ("", "anthropic", "httpx", "httpx2", "aiogram", "asyncio")
    before = {name: logging.getLogger(name).level for name in names}
    yield
    for name, level in before.items():
        logging.getLogger(name).setLevel(level)


def fail():
    raise ValueError(SECRET)


def error() -> ValueError:
    try:
        fail()
    except ValueError as raised:
        return raised


def test_a_line_of_json(capsys):
    configure("json", logging.INFO)

    logging.getLogger("company_check.watch").warning('the "watch" of %d\nfailed', 19)

    (line,) = capsys.readouterr().err.splitlines()
    entry = json.loads(line)
    assert list(entry) == ["time", "level", "module", "message"]
    written = datetime.fromisoformat(entry.pop("time"))
    assert abs(datetime.now(UTC) - written) < timedelta(minutes=1)
    assert entry == {"level": "WARNING", "module": "company_check.watch", "message": 'the "watch" of 19\nfailed'}


def test_a_readable_line(capsys):
    configure("text", logging.INFO)

    logging.getLogger("company_check.watch").info("%d watches", 3)
    logging.getLogger("company_check.watch").debug("not shown")

    (line,) = capsys.readouterr().err.splitlines()
    assert line.endswith(" INFO company_check.watch: 3 watches") and line[:2] == "20"


def test_the_kind_of_an_error_says_where_it_was_raised():
    assert kind_of(error()) == f"ValueError at test_logs.py:{fail.__code__.co_firstlineno + 1}"
    assert kind_of(ValueError(SECRET)) == "ValueError"


def test_the_place_is_in_this_package_if_there_is_one():
    with pytest.raises(TypeError) as raised:
        messages.split([None])
    # Raised by a module of Python, called from there.
    assert "messages.py" not in raised.traceback[-1].path.name
    assert kind_of(raised.value).startswith("TypeError at messages.py:")


@FORMATS
def test_the_text_of_an_error_is_never_logged(log_format, capsys):
    configure(log_format, logging.DEBUG)
    library = logging.getLogger("some.library")

    library.error("failed - %s: %s", "ValueError", error())
    library.error("failed", exc_info=error())
    library.error(f"failed after {error()}", exc_info=error())
    library.error(error())
    library.error("failed\n%s", SECRET)

    out, err = capsys.readouterr()
    assert SECRET not in out + err
    assert len(err.splitlines()) == 5
    assert err.count("ValueError at test_logs.py:") == 4


@FORMATS
def test_the_reasons_that_are_safe_to_log_are_logged(log_format, capsys):
    """This package gives an error itself only if it wrote the text, and otherwise its kind."""
    configure(log_format, logging.INFO)

    logging.getLogger("company_check.updates").error("not updated: %s", ImportFailedError("the new data is too small"))

    assert "not updated: the new data is too small" in capsys.readouterr().err


@FORMATS
def test_arguments_that_do_not_fit_are_left_out(log_format):
    """The logging module would print them, with an error of its own."""
    configure(log_format, logging.DEBUG)
    record = logging.LogRecord("some.library", logging.ERROR, __file__, 1, "failed %d", (SECRET,), None)

    line = logging.getLogger().handlers[-1].format(record)

    assert "failed %d" in line and SECRET not in line


@FORMATS
async def test_a_task_that_failed_unnoticed_is_logged_without_its_text(log_format, capsys):
    configure(log_format, logging.DEBUG)

    async def failing():
        fail()

    task = asyncio.create_task(failing())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    del task

    err = capsys.readouterr().err
    assert "Task exception was never retrieved" in err and "ValueError at test_logs.py:" in err
    assert SECRET not in err


@FORMATS
async def test_the_token_is_never_logged(log_format, capsys):
    configure(log_format, logging.DEBUG)
    url = f"https://api.telegram.org/bot{TOKEN}/getMe"
    logging.getLogger("httpx").setLevel(logging.DEBUG)

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200))) as client:
        await client.get(url)
    # Nothing listens on port 1.
    session = AiohttpSession(api=TelegramAPIServer.from_base("http://127.0.0.1:1"))
    async with Bot(TOKEN, session=session) as bot:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(anext(Dispatcher._listen_updates(bot)), 0.3)
    logging.getLogger("company_check").error("failed: %s", url, exc_info=OSError(url))
    logging.getLogger("company_check").error("failed: %s", TOKEN.replace(":", "%3A"))

    err = capsys.readouterr().err
    # Each of them was logged.
    assert "HTTP Request: GET https://api.telegram.org/bot***/getMe" in err
    assert "Failed to fetch updates - TelegramNetworkError" in err
    assert TOKEN.partition(":")[2] not in err


def test_the_requests_of_the_sources_are_not_logged(capsys):
    configure("json", logging.INFO)

    for name in ("httpx", "httpx2"):
        logging.getLogger(name).info("HTTP Request: GET %s", "https://webservicesp.anaf.ro/bilant?cui=19")

    assert capsys.readouterr().err == ""


def test_a_library_that_set_up_its_own_log_does_not_escape(tmp_path):
    """ANTHROPIC_LOG makes that library log everything in its own way, as soon as it is imported."""
    code = (
        "import logging\nfrom company_check.logs import configure\nimport anthropic\n"
        "configure('json', logging.INFO)\nlogging.getLogger('anthropic').info('one')\n"
        "logging.getLogger('anthropic').debug('the whole request')"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        env={"ANTHROPIC_LOG": "debug", "PYTHONPATH": ":".join(sys.path)},
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=60,
    )

    (line,) = done.stderr.splitlines()
    assert json.loads(line)["message"] == "one"


@pytest.mark.parametrize("value", ["json", None])
def test_the_setting_chooses_the_format(monkeypatch, capsys, value):
    async def run_bot():
        logging.getLogger("company_check").info("running")

    monkeypatch.chdir("/")
    monkeypatch.delenv("LOG_FORMAT", raising=False)
    if value:
        monkeypatch.setenv("LOG_FORMAT", value)
    monkeypatch.setattr(cli, "run_bot", run_bot)

    cli.main(["bot"])

    assert capsys.readouterr().err.startswith('{"time": ') == (value == "json")


def test_an_unknown_format_is_explained(monkeypatch):
    monkeypatch.setenv("LOG_FORMAT", "xml")

    with pytest.raises(SystemExit) as stopped:
        cli.main(["bot"])

    assert "LOG_FORMAT" in str(stopped.value) and "text" in str(stopped.value) and "json" in str(stopped.value)
