"""The daily look for a new registry file, and its import by the running bot."""

import asyncio
import logging
import os
import signal
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import asyncpg
import httpx
import pytest
from aiogram.exceptions import TelegramConflictError
from aiogram.methods import GetUpdates
from fakes import fake_bot
from test_bot import polling_session
from test_onrc import STATUS_HEADER, STATUSES, Portal, csv, stored

from company_check import bot as app
from company_check import db, updates
from company_check.presentation import BUCHAREST
from company_check.sources import onrc

NEW, OLDER = date(2026, 12, 3), date(2026, 11, 5)


@pytest.fixture
def portal():
    return Portal()


@pytest.fixture
async def bot(deps, portal, database_arguments, monkeypatch):
    """The dependencies of a bot whose data.gov.ro is `portal`."""

    async def create_pool(settings):
        return await asyncpg.create_pool(**database_arguments, min_size=1, max_size=2)

    monkeypatch.setattr(updates, "create_pool", create_pool)
    async with portal.client() as client:
        yield replace(deps, http=client)


def downloads(portal) -> int:
    return len([url for url in portal.requested if url.endswith("od_firme.csv")])


async def file_date(pool) -> date | None:
    return await pool.fetchval("SELECT file_date FROM onrc_import")


async def day_of_ticks(deps, clock, hours=24) -> None:
    """A day of a running bot, without the waiting."""
    end = clock.now + timedelta(hours=hours)
    while clock.now < end:
        await updates.look_if_due(deps)
        clock.now += timedelta(minutes=5)


def break_download(portal) -> None:
    async def content():
        yield csv(STATUS_HEADER, STATUSES)
        raise httpx.RemoteProtocolError("peer closed connection")

    class Again:
        """Breaks each time it is downloaded."""

        def __aiter__(self):
            return content()

    portal.files["od_stare_firma.csv"] = Again()


async def test_a_new_file_is_imported_once_and_then_looked_for_once_a_day(bot, portal, clock, caplog):
    caplog.set_level(logging.INFO)

    await day_of_ticks(bot, clock, hours=1)
    assert await file_date(bot.pool) == NEW
    assert (downloads(portal), len(portal.searches)) == (1, 2)

    portal.searches.clear()
    portal.requested.clear()
    await day_of_ticks(bot, clock, hours=5 * 24)

    # Nothing but one search a day.
    assert len(portal.searches) == len(portal.requested) == 5
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


async def test_the_next_look_is_at_a_random_minute_of_the_next_night(bot, clock):
    seen = set()
    for _ in range(20):
        await bot.pool.execute("DELETE FROM onrc_look")
        await updates.look_if_due(bot)
        local = (await db.fetch_look(bot.pool))["next_at"].astimezone(BUCHAREST)
        assert local.date() == date(2026, 12, 24) and 2 <= local.hour < 6
        seen.add((local.hour, local.minute))
    assert len(seen) > 5


async def test_a_broken_download_is_tried_three_times_a_day_with_growing_pauses(bot, portal, clock, caplog):
    await db.save_look(bot.pool, clock.now, 0, clock.now)
    break_download(portal)
    tried = []

    while clock.now < datetime(2026, 12, 25, 12, tzinfo=UTC):
        before = len(portal.searches)
        await updates.look_if_due(bot)
        if len(portal.searches) > before:
            tried.append(clock.now)
        clock.now += timedelta(minutes=5)

    assert await file_date(bot.pool) is None
    days = [moment.astimezone(BUCHAREST).date().day for moment in tried]
    assert days == [23] * 3 + [24] * 3 + [25] * 3
    for first in (0, 3, 6):
        assert tried[first + 1] - tried[first] < tried[first + 2] - tried[first + 1]
        assert tried[first + 1] - tried[first] >= timedelta(minutes=30)
    assert "RemoteProtocolError" in caplog.text and "attempt 1 of 3" in caplog.text


async def test_a_retry_that_works_ends_the_attempts(bot, portal, clock):
    whole = portal.files["od_stare_firma.csv"]
    break_download(portal)
    await updates.look_if_due(bot)
    portal.files["od_stare_firma.csv"] = whole
    clock.now += timedelta(minutes=29)
    await updates.look_if_due(bot)
    assert await file_date(bot.pool) is None

    clock.now += timedelta(minutes=1)
    await updates.look_if_due(bot)

    assert await file_date(bot.pool) == NEW
    assert (await db.fetch_look(bot.pool))["next_at"] > clock.now + timedelta(hours=3)


@pytest.mark.parametrize(
    ("error", "again"),
    [
        (httpx.ConnectError("x"), True),
        (httpx.ReadTimeout("x"), True),
        (httpx.DecodingError("x"), True),
        (httpx.HTTPStatusError("x", request=None, response=httpx.Response(503)), True),
        (httpx.HTTPStatusError("x", request=None, response=httpx.Response(404)), False),
        (ConnectionResetError("x"), True),
        (asyncpg.ConnectionDoesNotExistError("x"), True),
        (asyncpg.AdminShutdownError("x"), True),
        (asyncpg.InterfaceError("connection is closed"), True),
        (onrc.ImportRunningError("x"), True),
        (onrc.ImportFailedError("the new data is too small"), False),
        (asyncpg.DiskFullError("x"), False),
        (ValueError("SECRET"), False),
    ],
    ids=lambda value: type(value).__name__,
)
async def test_only_failures_of_the_connection_are_tried_again_the_same_day(
    bot, clock, monkeypatch, caplog, error, again
):
    async def import_latest(*args, **kwargs):
        raise error

    monkeypatch.setattr(updates, "import_latest", import_latest)

    await updates.look_if_due(bot)

    wait = (await db.fetch_look(bot.pool))["next_at"] - clock.now
    assert (wait == timedelta(minutes=30)) == again
    assert again or wait > timedelta(hours=6)
    levels = {record.levelname for record in caplog.records}
    assert ("ERROR" in levels) != again
    assert "SECRET" not in caplog.text


async def test_data_that_fails_the_checks_is_an_error_with_its_reason(bot, portal, clock, caplog):
    portal.files["od_firme.csv"] = portal.files["od_firme.csv"].replace(b"CUI^", b"CIF^")

    await day_of_ticks(bot, clock, hours=12)

    assert len([url for url in portal.requested if url.endswith("od_firme.csv")]) == 1
    (record,) = [record for record in caplog.records if record.levelname == "ERROR"]
    assert "od_firme.csv has no column CUI" in record.getMessage()


async def test_a_bot_killed_again_and_again_does_not_download_without_end(bot, portal, clock, monkeypatch):
    calls = []

    class Killed(BaseException):
        pass

    async def import_latest(*args, **kwargs):
        calls.append(clock.now)
        raise Killed

    monkeypatch.setattr(updates, "import_latest", import_latest)
    for _ in range(12 * 12):
        try:
            await updates.look_if_due(bot)
        except Killed:
            pass
        clock.now += timedelta(minutes=5)

    assert len(calls) == 3


async def test_an_import_by_hand_and_one_by_the_bot_never_run_together(bot, portal, clock, caplog):
    caplog.set_level(logging.INFO)
    async with bot.pool.acquire() as other, other.transaction():
        await other.execute("SELECT pg_advisory_xact_lock($1)", onrc._IMPORT_LOCK)

        await updates.look_if_due(bot)

    assert portal.requested == []
    assert "another registry import is running" in caplog.text
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


async def test_old_data_is_logged_as_a_warning(bot, portal, clock, caplog):
    clock.today = NEW + timedelta(days=60)
    await updates.look_if_due(bot)
    assert "WARNING" not in [record.levelname for record in caplog.records]

    clock.now += timedelta(days=2)
    clock.today = NEW + timedelta(days=61)
    await updates.look_if_due(bot)

    assert "2026-12-03" in [r for r in caplog.records if r.levelname == "WARNING"][0].getMessage()


# --- The running bot ---


class Stopped(Exception):
    pass


async def pauses(monkeypatch, deps, most: int, looked: list) -> list[tuple[float, int]]:
    """Run the updates until the last of so many pauses. Return each, with the number of looks before it."""
    slept = []

    async def sleep(seconds):
        slept.append((seconds, len(looked)))
        if len(slept) == most:
            raise Stopped

    async def import_latest(*args, **kwargs):
        looked.append(True)
        return NEW

    monkeypatch.setattr(updates, "import_latest", import_latest)
    monkeypatch.setattr(updates.asyncio, "sleep", sleep)
    with pytest.raises(Stopped):
        await updates.update_forever(deps)
    return slept


@pytest.mark.parametrize(
    ("ago", "looks"),
    [
        (None, 1),
        (timedelta(days=1, minutes=1), 1),
        # The next look is due, but the bot has only just started.
        (timedelta(hours=23), 0),
    ],
)
async def test_after_a_start_the_first_look_waits_unless_the_last_is_a_day_old(bot, clock, monkeypatch, ago, looks):
    if ago:
        await db.save_look(bot.pool, clock.now - ago, 1, clock.now - timedelta(minutes=1))

    slept = await pauses(monkeypatch, bot, 2, [])

    assert slept[0][0] >= 60
    assert [before for _, before in slept] == [looks, 1]


async def test_a_database_that_is_away_does_not_end_the_updates(bot, clock, monkeypatch, caplog):
    fetch = db.fetch_look
    answers = [OSError("SECRET"), OSError("SECRET")]

    async def fetch_look(pool):
        if answers:
            raise answers.pop()
        return await fetch(pool)

    monkeypatch.setattr(db, "fetch_look", fetch_look)

    slept = await pauses(monkeypatch, bot, 4, [])

    assert slept[-1][1] == 1
    assert "OSError" in caplog.text and "SECRET" not in caplog.text


async def test_a_bot_that_stops_during_an_import_keeps_the_old_data(bot, portal):
    async with Portal(day="05.11.2026").client() as client:
        await onrc.import_latest(bot.pool, client, today=date(2026, 12, 1))
    before = await stored(bot.pool)
    started = asyncio.Event()

    async def hanging():
        yield csv(STATUS_HEADER, STATUSES)
        started.set()
        await asyncio.Event().wait()

    portal.files["od_stare_firma.csv"] = hanging()
    telegram = fake_bot()
    polling_session(telegram, lambda method: None)
    serving = asyncio.create_task(app.serve(bot, telegram))
    await asyncio.wait_for(started.wait(), 5)
    connections = [await bot.pool.acquire(timeout=1) for _ in range(bot.pool.get_max_size())]
    for connection in connections:
        # Each connection of the pool is still there for checks.
        assert await connection.fetchval("SELECT file_date FROM onrc_import") == OLDER
        await bot.pool.release(connection)

    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(serving, 5)

    assert await stored(bot.pool) == before and await file_date(bot.pool) == OLDER
    assert await bot.pool.fetchval("SELECT pg_try_advisory_lock($1)", onrc._IMPORT_LOCK)


async def test_updates_start_only_once_polling_works(bot, portal, monkeypatch):
    """A second bot with the same token gives up before it could download anything."""
    telegram = fake_bot()
    polling_session(
        telegram, lambda method: TelegramConflictError(method, "x") if isinstance(method, GetUpdates) else None
    )

    with pytest.raises(app.PollingConflict):
        await asyncio.wait_for(app.serve(bot, telegram), 5)

    assert portal.requested == []
