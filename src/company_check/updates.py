"""Automatic updates of the imported data: once a day the running bot looks for new files of each dataset, and imports
them in the background, one dataset after the other.

When to look next is stored for each dataset, so that a bot that is restarted often neither looks each time nor forgets
to.
"""

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import asyncpg
import httpx

from company_check import db
from company_check.db import create_pool
from company_check.graph import Deps
from company_check.logs import kind_of
from company_check.presentation import BUCHAREST, is_old
from company_check.sources import balances, funds, sanctions, seap
from company_check.sources.common import ImportFailedError, ImportRunningError, may_be_temporary
from company_check.sources.onrc import import_latest

# The look is at a random minute between these hours in Romania, so that not every installation asks at once.
_HOURS = (2, 6)
_DAY = timedelta(days=1)
# How long to wait after a download or a connection that failed. After the last attempt the next is on another day.
_PAUSES = (timedelta(minutes=30), timedelta(hours=2))
_ATTEMPTS = len(_PAUSES) + 1
# How often the bot sees whether it is time, and how long it waits after a start. It costs one query.
_TICK_SECONDS = 5 * 60

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Dataset:
    # Which stored look says when to look next. It must never change.
    look_id: int
    # What the log calls it.
    name: str
    update: Callable[[asyncpg.Pool, Deps], Awaitable[None]]
    # A server that sends a little now and then never reaches a timeout, and would hold up the other datasets for ever.
    limit: timedelta = timedelta(hours=1)
    # Whether the stored data is of an earlier version, and the look that notes that it was seen to.
    outdated: Callable[[asyncpg.Pool], Awaitable[bool]] | None = None
    upgrade_look_id: int | None = None


async def _update_registry(pool: asyncpg.Pool, deps: Deps) -> None:
    file_date = await import_latest(pool, deps.http, today=deps.today())
    if is_old(file_date, deps.today()):
        logger.warning("the newest registry files found are of %s: has their title changed?", file_date)


async def _update_contracts(pool: asyncpg.Pool, deps: Deps) -> None:
    await seap.import_latest(pool, deps.http, today=deps.today())


async def _update_funds(pool: asyncpg.Pool, deps: Deps) -> None:
    try:
        await funds.import_latest(pool, deps.http)
    except funds.RegistryMissingError as error:
        # As on a new installation. The next look tries again.
        logger.info("%s", error)


async def _update_sanctions(pool: asyncpg.Pool, deps: Deps) -> None:
    try:
        await sanctions.import_latest(pool, deps.http, now=deps.now())
    except sanctions.CutOffError as error:
        # As a download that broke off, which is tried again on the same day.
        logger.warning("%s", error)
        raise httpx.RemoteProtocolError("the list was cut off") from None


async def _update_balances(pool: asyncpg.Pool, deps: Deps) -> None:
    await balances.import_latest(pool, deps.http)


# Its files have more than 1 GB, and take minutes even when all is well.
REGISTRY = Dataset(db.REGISTRY_LOOK, "registry", _update_registry, limit=timedelta(hours=2))
CONTRACTS = Dataset(db.CONTRACTS_LOOK, "public contracts", _update_contracts)
FUNDS = Dataset(db.FUNDS_LOOK, "EU-funded projects", _update_funds)
SANCTIONS = Dataset(db.SANCTIONS_LOOK, "EU sanctions list", _update_sanctions)
# Its files have about 1.2 GB.
BALANCES = Dataset(
    db.BALANCES_LOOK,
    "balance sheets",
    _update_balances,
    limit=timedelta(hours=2),
    outdated=balances.lacks_kept,
    upgrade_look_id=db.BALANCES_UPGRADE_LOOK,
)
# The projects come after the registry, whose names they need.
DATASETS = (REGISTRY, CONTRACTS, FUNDS, SANCTIONS, BALANCES)


def _tomorrow(now: datetime) -> datetime:
    first, last = _HOURS
    start = (now.astimezone(BUCHAREST) + _DAY).replace(hour=first, minute=0, second=0, microsecond=0)
    return start + timedelta(minutes=random.randrange((last - first) * 60))


def _is_connection_failure(error: Exception) -> bool:
    """Whether the download or a connection failed, and not the data."""
    if isinstance(error, httpx.HTTPError):
        return may_be_temporary(error)
    # The third is a database that is shutting down or starting.
    return isinstance(
        error, (OSError, asyncpg.PostgresConnectionError, asyncpg.OperatorInterventionError, asyncpg.InterfaceError)
    )


async def look_if_due(deps: Deps, dataset: Dataset, at_once: bool = False) -> None:
    """Look for new files of a dataset, and import them, if it is time to, or `at_once`."""
    now, last = deps.now(), await db.fetch_look(deps.pool, dataset.look_id)
    if last and now < last["next_at"] and not at_once:
        return
    # A look made at once starts anew: the one before it did not fail.
    same_day = (
        last and not at_once and last["looked_at"].astimezone(BUCHAREST).date() == now.astimezone(BUCHAREST).date()
    )
    attempt = last["attempt"] + 1 if same_day else 1

    def next_attempt() -> datetime:
        return deps.now() + _PAUSES[attempt - 1] if attempt < _ATTEMPTS else _tomorrow(now)

    # As if it had failed already: a bot that is stopped or killed each time must not download without end.
    await db.save_look(deps.pool, now, attempt, next_attempt(), dataset.look_id)
    try:
        # Its own connection, because an import keeps it for minutes.
        async with await create_pool(deps.settings) as pool:
            # Cancels the import, which leaves the old data. The TimeoutError counts as a failed connection.
            async with asyncio.timeout(dataset.limit.total_seconds()):
                await dataset.update(pool, deps)
    except ImportRunningError as error:
        logger.info("no look for a new %s file: %s", dataset.name, error)
        next_at = next_attempt()
    except ImportFailedError as error:
        logger.error("the %s could not be updated: %s", dataset.name, error)
        next_at = _tomorrow(now)
    except Exception as error:
        if _is_connection_failure(error):
            logger.warning(
                "the %s update failed, attempt %d of %d: %s", dataset.name, attempt, _ATTEMPTS, kind_of(error)
            )
            next_at = next_attempt()
        else:
            logger.error("the %s could not be updated: %s", dataset.name, kind_of(error))
            next_at = _tomorrow(now)
    else:
        next_at = _tomorrow(now)
    await db.save_look(deps.pool, now, attempt, next_at, dataset.look_id)


async def _looked_lately(deps: Deps, dataset: Dataset) -> bool:
    last = await db.fetch_look(deps.pool, dataset.look_id)
    return last is not None and deps.now() - last["looked_at"] <= _DAY


async def _just_upgraded(deps: Deps, dataset: Dataset) -> bool:
    """Whether the stored data is of an earlier version and this is not yet noted. Then it is noted.

    Only once, so that a look that fails or finds nothing is not made again at every start.
    """
    if dataset.outdated is None or await db.fetch_look(deps.pool, dataset.upgrade_look_id):
        return False
    if not await dataset.outdated(deps.pool):
        return False
    now = deps.now()
    await db.save_look(deps.pool, now, 1, now, dataset.upgrade_look_id)
    return True


async def update_forever(deps: Deps) -> None:
    """Keep the imported data new.

    After a start the first look waits, unless the last one is more than a day old or the data is of an earlier version.
    """
    starting = True
    while True:
        for dataset in DATASETS:
            try:
                if starting and await _just_upgraded(deps, dataset):
                    await look_if_due(deps, dataset, at_once=True)
                elif not starting or not await _looked_lately(deps, dataset):
                    await look_if_due(deps, dataset)
            except Exception as error:
                logger.error("the %s update could not be planned: %s", dataset.name, kind_of(error))
        starting = False
        await asyncio.sleep(_TICK_SECONDS)
