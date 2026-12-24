"""Automatic registry updates: once a day the running bot looks for a new file, and imports it in the background.

When to look next is stored, so that a bot that is restarted often neither looks each time nor forgets to.
"""

import asyncio
import logging
import random
from datetime import datetime, timedelta

import asyncpg
import httpx

from company_check import db
from company_check.db import create_pool
from company_check.graph import Deps
from company_check.logs import kind_of
from company_check.presentation import BUCHAREST, is_old
from company_check.sources.common import may_be_temporary
from company_check.sources.onrc import ImportFailedError, ImportRunningError, import_latest

# The look is at a random minute between these hours in Romania, so that not every installation asks at once.
_HOURS = (2, 6)
_DAY = timedelta(days=1)
# How long to wait after a download or a connection that failed. After the last attempt the next is on another day.
_PAUSES = (timedelta(minutes=30), timedelta(hours=2))
_ATTEMPTS = len(_PAUSES) + 1
# How often the bot sees whether it is time, and how long it waits after a start. It costs one query.
_TICK_SECONDS = 5 * 60

logger = logging.getLogger(__name__)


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


async def look_if_due(deps: Deps) -> None:
    """Look for a new registry file, and import it, if it is time to."""
    now, last = deps.now(), await db.fetch_look(deps.pool)
    if last and now < last["next_at"]:
        return
    same_day = last and last["looked_at"].astimezone(BUCHAREST).date() == now.astimezone(BUCHAREST).date()
    attempt = last["attempt"] + 1 if same_day else 1

    def next_attempt() -> datetime:
        return deps.now() + _PAUSES[attempt - 1] if attempt < _ATTEMPTS else _tomorrow(now)

    # As if it had failed already: a bot that is stopped or killed each time must not download without end.
    await db.save_look(deps.pool, now, attempt, next_attempt())
    try:
        # Its own connection, because an import keeps it for minutes.
        async with await create_pool(deps.settings) as pool:
            file_date = await import_latest(pool, deps.http, today=deps.today())
    except ImportRunningError as error:
        logger.info("no look for a new registry file: %s", error)
        next_at = next_attempt()
    except ImportFailedError as error:
        logger.error("the registry could not be updated: %s", error)
        next_at = _tomorrow(now)
    except Exception as error:
        if _is_connection_failure(error):
            logger.warning("the registry update failed, attempt %d of %d: %s", attempt, _ATTEMPTS, kind_of(error))
            next_at = next_attempt()
        else:
            logger.error("the registry could not be updated: %s", kind_of(error))
            next_at = _tomorrow(now)
    else:
        if is_old(file_date, deps.today()):
            logger.warning("the newest registry files found are of %s: has their title changed?", file_date)
        next_at = _tomorrow(now)
    await db.save_look(deps.pool, now, attempt, next_at)


async def _looked_lately(deps: Deps) -> bool:
    last = await db.fetch_look(deps.pool)
    return last is not None and deps.now() - last["looked_at"] <= _DAY


async def update_forever(deps: Deps) -> None:
    """Keep the registry data new. After a start the first look waits, unless the last one is more than a day old."""
    starting = True
    while True:
        try:
            if not starting or not await _looked_lately(deps):
                await look_if_due(deps)
        except Exception as error:
            logger.error("the registry update could not be planned: %s", kind_of(error))
        starting = False
        await asyncio.sleep(_TICK_SECONDS)
