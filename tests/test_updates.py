"""The daily look for new files of each dataset, and their import by the running bot."""

import asyncio
import logging
import os
import signal
import threading
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import asyncpg
import httpx
import pytest
import test_seap
from aiogram.exceptions import TelegramConflictError
from aiogram.methods import GetUpdates
from fakes import fake_bot
from test_bot import polling_session
from test_onrc import STATUS_HEADER, STATUSES, Portal, csv, stored

from company_check import bot as app
from company_check import db, updates
from company_check.presentation import BUCHAREST
from company_check.sources import balances, funds, onrc, sanctions, seap
from company_check.sources.common import ImportFailedError

NEW, OLDER = date(2026, 12, 3), date(2026, 11, 5)


@pytest.fixture
def portal():
    return Portal()


@pytest.fixture
async def bot(deps, portal, database_arguments, monkeypatch):
    """The dependencies of a bot whose data.gov.ro is `portal`, which has only the registry."""
    monkeypatch.setattr(updates, "DATASETS", (updates.REGISTRY,))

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
        await updates.look_if_due(deps, updates.REGISTRY)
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
        await updates.look_if_due(bot, updates.REGISTRY)
        local = (await db.fetch_look(bot.pool, db.REGISTRY_LOOK))["next_at"].astimezone(BUCHAREST)
        assert local.date() == date(2026, 12, 24) and 2 <= local.hour < 6
        seen.add((local.hour, local.minute))
    assert len(seen) > 5


async def test_a_broken_download_is_tried_three_times_a_day_with_growing_pauses(bot, portal, clock, caplog):
    await db.save_look(bot.pool, clock.now, 0, clock.now, db.REGISTRY_LOOK)
    break_download(portal)
    tried = []

    while clock.now < datetime(2026, 12, 25, 12, tzinfo=UTC):
        before = len(portal.searches)
        await updates.look_if_due(bot, updates.REGISTRY)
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
    await updates.look_if_due(bot, updates.REGISTRY)
    portal.files["od_stare_firma.csv"] = whole
    clock.now += timedelta(minutes=29)
    await updates.look_if_due(bot, updates.REGISTRY)
    assert await file_date(bot.pool) is None

    clock.now += timedelta(minutes=1)
    await updates.look_if_due(bot, updates.REGISTRY)

    assert await file_date(bot.pool) == NEW
    assert (await db.fetch_look(bot.pool, db.REGISTRY_LOOK))["next_at"] > clock.now + timedelta(hours=3)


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

    await updates.look_if_due(bot, updates.REGISTRY)

    wait = (await db.fetch_look(bot.pool, db.REGISTRY_LOOK))["next_at"] - clock.now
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
            await updates.look_if_due(bot, updates.REGISTRY)
        except Killed:
            pass
        clock.now += timedelta(minutes=5)

    assert len(calls) == 3


async def test_an_import_by_hand_and_one_by_the_bot_never_run_together(bot, portal, clock, caplog):
    caplog.set_level(logging.INFO)
    async with bot.pool.acquire() as other, other.transaction():
        await other.execute("SELECT pg_advisory_xact_lock($1)", db.REGISTRY_LOCK)

        await updates.look_if_due(bot, updates.REGISTRY)

    assert portal.requested == []
    assert "another registry import is running" in caplog.text
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


async def test_old_data_is_logged_as_a_warning(bot, portal, clock, caplog):
    clock.today = NEW + timedelta(days=60)
    await updates.look_if_due(bot, updates.REGISTRY)
    assert "WARNING" not in [record.levelname for record in caplog.records]

    clock.now += timedelta(days=2)
    clock.today = NEW + timedelta(days=61)
    await updates.look_if_due(bot, updates.REGISTRY)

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
        await db.save_look(bot.pool, clock.now - ago, 1, clock.now - timedelta(minutes=1), db.REGISTRY_LOOK)

    slept = await pauses(monkeypatch, bot, 2, [])

    assert slept[0][0] >= 60
    assert [before for _, before in slept] == [looks, 1]


async def upgraded(deps, monkeypatch, outcome: Exception | None = None) -> list:
    """An installation whose balance sheets were imported before this version. Return the list of its imports."""
    monkeypatch.setattr(updates, "DATASETS", (updates.BALANCES,))
    await deps.pool.execute("INSERT INTO balance_import VALUES ('{2025}', '{\"2025 3 x 2024-01-01\"}', now())")
    last, next_at = deps.now() - timedelta(hours=1), deps.now() + timedelta(hours=20)
    await db.save_look(deps.pool, last, 1, next_at, db.BALANCES_LOOK)
    looked = []

    async def import_latest(pool, client):
        looked.append(True)
        if outcome:
            raise outcome

    monkeypatch.setattr(balances, "import_latest", import_latest)
    return looked


@pytest.mark.parametrize("outcome", [None, ImportFailedError("no"), httpx.ConnectError("no")])
async def test_an_upgrade_looks_for_the_balance_sheets_at_once_and_only_once(bot, clock, monkeypatch, outcome):
    looked = await upgraded(bot, monkeypatch, outcome)

    await pauses(monkeypatch, bot, 1, [])
    assert looked == [True]

    # Another start soon after: the import left the old files, as it failed or found nothing.
    clock.now += timedelta(minutes=10)
    await pauses(monkeypatch, bot, 2, [])

    assert looked == [True]


async def test_an_upgrade_keeps_the_later_looks_as_planned(bot, clock, monkeypatch):
    looked = await upgraded(bot, monkeypatch, httpx.ConnectError("no"))
    await pauses(monkeypatch, bot, 1, [])

    clock.now += timedelta(minutes=31)
    await pauses(monkeypatch, bot, 2, [])

    assert looked == [True, True]


async def test_a_database_that_is_away_does_not_end_the_updates(bot, clock, monkeypatch, caplog):
    fetch = db.fetch_look
    answers = [OSError("SECRET"), OSError("SECRET")]

    async def fetch_look(*args):
        if answers:
            raise answers.pop()
        return await fetch(*args)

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
    # The checks still have every connection of the pool.
    free = bot.pool.get_idle_size() + bot.pool.get_max_size() - bot.pool.get_size()

    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(serving, 5)

    assert free == bot.pool.get_max_size()
    assert await stored(bot.pool) == before and await file_date(bot.pool) == OLDER
    assert await bot.pool.fetchval("SELECT pg_try_advisory_lock($1)", db.REGISTRY_LOCK)


async def test_updates_start_only_once_polling_works(bot, monkeypatch):
    """A second bot with the same token gives up before it could download anything."""
    started = []

    async def update_forever(deps):
        started.append(True)

    monkeypatch.setattr(app, "update_forever", update_forever)
    telegram = fake_bot()
    polling_session(
        telegram, lambda method: TelegramConflictError(method, "x") if isinstance(method, GetUpdates) else None
    )

    with pytest.raises(app.PollingConflict):
        await asyncio.wait_for(app.serve(bot, telegram), 5)

    assert started == []


# --- Several datasets ---


@pytest.fixture
def imports(monkeypatch):
    """Imports that only record that they ran, or fail with the error given for them."""
    monkeypatch.setattr(updates, "DATASETS", (updates.REGISTRY, updates.CONTRACTS, updates.FUNDS))
    ran, errors = [], {}

    def importer(name, result):
        async def import_latest(*args, **kwargs):
            ran.append(name)
            if name in errors:
                raise errors[name]
            return result

        return import_latest

    monkeypatch.setattr(updates, "import_latest", importer("registry", NEW))
    monkeypatch.setattr(seap, "import_latest", importer("contracts", "2026-Q3"))
    monkeypatch.setattr(funds, "import_latest", importer("eu_funds", NEW))
    return ran, errors


async def one_tick(monkeypatch, deps) -> None:
    async def sleep(seconds):
        raise Stopped

    monkeypatch.setattr(updates.asyncio, "sleep", sleep)
    with pytest.raises(Stopped):
        await updates.update_forever(deps)


def test_the_bot_updates_every_dataset_and_each_has_its_own_look():
    assert updates.DATASETS == (
        updates.REGISTRY,
        updates.CONTRACTS,
        updates.FUNDS,
        updates.SANCTIONS,
        updates.BALANCES,
    )
    assert [dataset.look_id for dataset in updates.DATASETS] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize(
    "error",
    [OSError("SECRET"), onrc.ImportFailedError("too small"), ValueError("SECRET")],
    ids=lambda e: type(e).__name__,
)
@pytest.mark.parametrize("failing", ["registry", "contracts", "eu_funds"])
async def test_a_dataset_that_fails_does_not_stop_the_others(bot, imports, monkeypatch, caplog, failing, error):
    ran, errors = imports
    errors[failing] = error

    await one_tick(monkeypatch, bot)

    assert ran == ["registry", "contracts", "eu_funds"]
    names = {"registry": "the registry", "contracts": "the public contracts", "eu_funds": "the EU-funded projects"}
    assert [source for source, name in names.items() if name in caplog.text] == [failing]
    assert "SECRET" not in caplog.text


async def test_a_look_that_cannot_be_planned_does_not_stop_the_others(bot, imports, monkeypatch, caplog):
    fetch = db.fetch_look

    async def fetch_look(pool, look_id):
        if look_id == 1:
            raise OSError("SECRET")
        return await fetch(pool, look_id)

    monkeypatch.setattr(db, "fetch_look", fetch_look)

    await one_tick(monkeypatch, bot)

    assert imports[0] == ["contracts", "eu_funds"]
    assert "the registry update could not be planned: OSError" in caplog.text


async def test_each_dataset_has_its_own_schedule(bot, imports, clock, monkeypatch):
    """A bot that already looked for the registry today still looks for the contracts, once."""
    ran, errors = imports
    await db.save_look(bot.pool, clock.now, 1, clock.now + timedelta(days=1), db.REGISTRY_LOOK)
    errors["contracts"] = OSError()

    await one_tick(monkeypatch, bot)
    assert ran == ["contracts", "eu_funds"]

    looks = {
        dataset.look_id: (await db.fetch_look(bot.pool, dataset.look_id))["next_at"] for dataset in updates.DATASETS
    }
    assert looks.pop(3) > clock.now + timedelta(hours=3)
    assert looks == {1: clock.now + timedelta(days=1), 2: clock.now + timedelta(minutes=30)}
    clock.now += timedelta(minutes=30)
    for dataset in updates.DATASETS:
        await updates.look_if_due(bot, dataset)
    assert ran == ["contracts", "eu_funds", "contracts"]


# --- An import that takes too long ---


async def trickle(first: bytes, wait=asyncio.sleep):
    """A download that never ends and never falls silent. `wait` is the real one, also where a test replaces it."""
    yield first
    while True:
        await wait(0.01)
        yield b"x"


def test_each_dataset_has_a_limit():
    hours = {dataset.name: dataset.limit / timedelta(hours=1) for dataset in updates.DATASETS}
    assert hours == {
        "registry": 2,
        "public contracts": 1,
        "EU-funded projects": 1,
        "EU sanctions list": 1,
        "balance sheets": 2,
    }


@pytest.mark.parametrize("phase", ["download", "reading", "transaction"])
async def test_an_import_that_takes_too_long_is_cancelled_and_the_next_goes_on(bot, clock, monkeypatch, caplog, phase):
    today = test_seap.TODAY
    clock.today = today
    old, new = test_seap.Portal(), test_seap.Portal()
    async with old.client() as client:
        await seap.import_latest(bot.pool, client, today=today)
    before = await test_seap.stored(bot.pool)
    new.datasets["achizitii-publice-2025"][1]["last_modified"] = "2025-07-30T00:00:00"
    new.files["q1.xlsx"] = test_seap.workbook(test_seap.row(number="NEW"))
    ran, finish, reached = [], threading.Event(), []

    async def next_one(pool, deps):
        ran.append(True)

    limited = replace(updates.CONTRACTS, limit=timedelta(seconds=1))
    monkeypatch.setattr(updates, "DATASETS", (limited, replace(updates.FUNDS, update=next_one)))
    if phase == "download":
        new.files["q2.xlsx"] = trickle(b"PK")
    elif phase == "reading":
        read = seap._read

        def slow(content, quarter):
            reached.append(quarter)
            finish.wait(10)
            return read(content, quarter)

        monkeypatch.setattr(seap, "_read", slow)

    try:
        async with new.client() as client, bot.pool.acquire() as other:
            if phase == "transaction":
                # What the import wants to write is held by someone else.
                await other.execute("BEGIN; LOCK TABLE seap_contract IN SHARE MODE")
            await asyncio.wait_for(one_tick(monkeypatch, replace(bot, http=client)), 8)
            if phase == "transaction":
                await other.execute("ROLLBACK")
    finally:
        finish.set()

    last_file = {"download": "q2.xlsx", "reading": "q4.xlsx", "transaction": "q2.xlsx"}[phase]
    assert new.downloaded[-1] == last_file and (phase != "reading" or reached == ["2024-Q4"])
    assert ran == [True]
    assert "the public contracts update failed, attempt 1 of 3: TimeoutError" in caplog.text
    assert (await db.fetch_look(bot.pool, 2))["next_at"] == clock.now + timedelta(minutes=30)
    assert await test_seap.stored(bot.pool) == before
    async with bot.pool.acquire() as connection, connection.transaction():
        assert await connection.fetchval("SELECT pg_try_advisory_xact_lock($1)", db.CONTRACTS_LOCK)


async def test_a_registry_that_takes_too_long_keeps_the_old_data(bot, portal, clock, caplog):
    async with Portal(day="05.11.2026").client() as client:
        await onrc.import_latest(bot.pool, client, today=date(2026, 12, 1))
    before = await stored(bot.pool)
    portal.files["od_stare_firma.csv"] = trickle(csv(STATUS_HEADER, STATUSES))

    await asyncio.wait_for(updates.look_if_due(bot, replace(updates.REGISTRY, limit=timedelta(seconds=1))), 8)

    assert "the registry update failed, attempt 1 of 3: TimeoutError" in caplog.text
    assert await stored(bot.pool) == before and await file_date(bot.pool) == OLDER
    async with bot.pool.acquire() as connection, connection.transaction():
        assert await connection.fetchval("SELECT pg_try_advisory_xact_lock($1)", db.REGISTRY_LOCK)


async def test_the_eu_projects_wait_for_the_registry_without_an_error(bot, clock, caplog):
    """On a new installation. Nothing is asked of data.gov.ro, and the next look tries again."""
    caplog.set_level(logging.INFO)

    await updates.look_if_due(bot, updates.FUNDS)

    assert "the trade registry must be imported first" in caplog.text
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert await bot.pool.fetchval("SELECT count(*) FROM eu_project_import") == 0
    assert (await db.fetch_look(bot.pool, 3))["next_at"].astimezone(BUCHAREST).date() == date(2026, 12, 24)


async def test_a_sanctions_list_that_is_cut_off_is_asked_for_again_on_the_same_day(bot, clock, monkeypatch, caplog):
    error = sanctions.CutOffError("the EU sanctions list is cut off")

    async def import_latest(pool, client, now):
        assert now == clock.now
        raise error

    monkeypatch.setattr(sanctions, "import_latest", import_latest)

    await updates.look_if_due(bot, updates.SANCTIONS)
    assert (await db.fetch_look(bot.pool, 4))["next_at"] == clock.now + timedelta(minutes=30)
    assert "the EU sanctions list is cut off" in caplog.text and "attempt 1 of 3" in caplog.text

    # Another failure would be the same again.
    clock.now += timedelta(minutes=30)
    error = sanctions.ImportFailedError("no column")
    await updates.look_if_due(bot, updates.SANCTIONS)
    assert (await db.fetch_look(bot.pool, 4))["next_at"].astimezone(BUCHAREST).date() == date(2026, 12, 24)


async def test_the_bot_imports_the_balance_sheets(bot, clock, monkeypatch):
    ran = []

    async def import_latest(pool, client):
        ran.append(client is bot.http)

    monkeypatch.setattr(balances, "import_latest", import_latest)

    await updates.look_if_due(bot, updates.BALANCES)

    assert ran == [True]
    assert (await db.fetch_look(bot.pool, 5))["next_at"] > clock.now + timedelta(hours=3)
