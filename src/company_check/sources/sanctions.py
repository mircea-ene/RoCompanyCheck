"""The names of organisations on the EU list of financial sanctions, imported to be compared with a company's name.

The list also names people. Only rows of the type for enterprises are read, and nothing of the others is stored or
logged. A list that is cut off must never be stored: a name that is missing would read as "no organisation with this
name". The server gives no size, and has ended the file early as if it were complete.
"""

import asyncio
import csv
import io
import logging
from contextlib import aclosing
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import asyncpg
import httpx

from company_check.models import Fact, SourceResult
from company_check.names import before_state, search_name, up_to_form, without_status
from company_check.sources.common import ImportFailedError, ImportRunningError, download, log_failure

_SOURCE = "sanctions"
_HOST = "webgate.ec.europa.eu"
# The token is public: it is part of the official link.
LIST_URL = f"https://{_HOST}/fsd/fsf/public/files/csvFullSanctionsList_1_1/content?token=dG9rZW4tMjAxNw"
# The European Commission's own site for people, where the list can be searched by name.
PAGE_URL = "https://data.europa.eu/apps/eusanctionstracker/"

_DATE, _ENTITY, _REFERENCE, _TYPE, _NAME = COLUMNS = (
    "fileGenerationDate",
    "Entity_LogicalId",
    "Entity_EU_ReferenceNumber",
    "Entity_SubjectType",
    "NameAlias_WholeName",
)
_ENTERPRISE = "E"

# The list had 35 MB in December 2026. Far more could use up the memory of the bot.
MAX_FILE_BYTES = 150 * 10**6
# It took a minute. A server that sends a little now and then never reaches the timeout for one that sends nothing.
MAX_DOWNLOAD_SECONDS = 10 * 60
# An import fails with fewer names than this, the first one also with --force: the whole list had 15,985.
MIN_NAMES = 13_000
# A later one fails if it has fewer names, or organisations, than this share of the previous import. Real removals are
# few, and nobody would see that names are missing.
MIN_FRACTION_OF_PREVIOUS = 0.97
# One letter is too little to compare.
_MIN_LETTERS = 2

# A list last compared with the official one longer ago may lack changes. Its own date does not tell: that is the day of
# the last change, which can be weeks ago.
_OLD_AFTER = timedelta(days=7)
# How many of the organisations with the name are given by their reference.
_LISTED = 3

# Any fixed number other than those of the other imports and the tables.
_IMPORT_LOCK = 7_301_005

logger = logging.getLogger(__name__)


class CutOffError(ImportFailedError):
    """The list seems to have ended early. The next download may be whole."""


def _file_date(written: set[str]) -> date:
    try:
        return min(datetime.strptime(day, "%d/%m/%Y").date() for day in written)
    except ValueError:
        raise ImportFailedError("the EU sanctions list has no date that can be read") from None


def _read(content: bytes) -> tuple[date, set[tuple[str, str]]]:
    """The date of the list, and each name of an enterprise with the reference of the enterprise.

    It takes a second, so it must not run in the event loop.
    """
    if not content.endswith(b"\n"):
        raise CutOffError("the EU sanctions list is cut off: its last line has no end")
    names: set[tuple[str, str]] = set()
    dates: set[str] = set()
    total = enterprises = unusable = 0
    try:
        text = io.TextIOWrapper(io.BytesIO(content), encoding="utf-8-sig", newline="")
        rows = csv.reader(text, delimiter=";", strict=True)
        header = next(rows, [])
        if missing := [column for column in COLUMNS if column not in header]:
            raise ImportFailedError(f"the EU sanctions list has no column {', '.join(missing)}")
        positions = [header.index(column) for column in COLUMNS]
        for row in rows:
            total += 1
            if len(row) != len(header):
                raise CutOffError(f"the EU sanctions list is cut off or damaged: row {total} is not whole")
            day, entity, reference, kind, name = (row[position] for position in positions)
            dates.add(day)
            # Of an enterprise there are also rows without a name, such as those with an address.
            if kind != _ENTERPRISE or not name:
                continue
            enterprises += 1
            if len(key := search_name(name)) < _MIN_LETTERS:
                unusable += 1
            else:
                names.add((key, reference or entity))
    except (csv.Error, UnicodeDecodeError) as error:
        # Only the kind: the text could quote the list.
        raise CutOffError(f"the EU sanctions list cannot be read to its end ({type(error).__name__})") from None
    logger.info(
        "%d rows read, %d with the name of an enterprise, %d different names; left out: %d too short to compare",
        total,
        enterprises,
        len(names),
        unusable,
    )
    return _file_date(dates), names


def _organisations(names: set[tuple[str, str]]) -> int:
    return len({reference for _, reference in names})


async def _load(client: httpx.AsyncClient) -> bytes:
    logger.info("loading the EU sanctions list")
    async with (
        asyncio.timeout(MAX_DOWNLOAD_SECONDS),
        aclosing(download(client, LIST_URL, _HOST, MAX_FILE_BYTES)) as chunks,
    ):
        return b"".join([chunk async for chunk in chunks])


async def import_latest(
    pool: asyncpg.Pool, client: httpx.AsyncClient, force: bool = False, now: datetime | None = None
) -> date:
    """Import the list, unless the same one is already imported. Return its date.

    All of it is one transaction: a failed or cancelled import leaves the old data, and the time of the last check.
    """
    # From before the download, so that the check never seems newer than it is.
    now = now or datetime.now(UTC)
    async with pool.acquire() as connection, connection.transaction():
        if not await connection.fetchval("SELECT pg_try_advisory_xact_lock($1)", _IMPORT_LOCK):
            raise ImportRunningError("another import of the EU sanctions list is running")

        file_date, names = await asyncio.to_thread(_read, await _load(client))
        # It would never be said to be old, and would keep out every later list.
        if file_date > now.astimezone(ZoneInfo("Europe/Bucharest")).date() + timedelta(days=1):
            raise ImportFailedError("the EU sanctions list has a date in the future")
        before = await connection.fetchval("SELECT file_date FROM sanctions_import")
        stored = {tuple(row) for row in await connection.fetch("SELECT search, reference FROM sanctioned_name")}
        if before and not force:
            if (file_date, names) == (before, stored):
                await connection.execute("UPDATE sanctions_import SET checked_at = $1", now)
                logger.info("the EU sanctions list of %s is already imported", file_date)
                return file_date
            if file_date < before:
                raise ImportFailedError(
                    f"the EU sanctions list found is of {file_date}, but that of {before} is already imported: to go "
                    "back to the older one, use --force"
                )
        new, old = (len(names), _organisations(names)), (len(stored), _organisations(stored))
        shrunk = any(
            now_there < previous * MIN_FRACTION_OF_PREVIOUS for now_there, previous in zip(new, old, strict=True)
        )
        if shrunk and not force:
            raise CutOffError(
                f"the EU sanctions list is too small: {new[0]} names of {new[1]} organisations, previously {old[0]} of "
                f"{old[1]}. If the EU has removed so many, use --force to import it"
            )
        if len(names) < MIN_NAMES and (before is None or not force):
            allowed = ". If the EU has removed so many, use --force to import it" if before else ""
            raise CutOffError(f"the EU sanctions list is too small: {len(names)} names, expected {MIN_NAMES}{allowed}")

        # DELETE, not TRUNCATE: readers keep seeing the old rows until the commit.
        await connection.execute("DELETE FROM sanctioned_name")
        await connection.copy_records_to_table("sanctioned_name", records=list(names))
        await connection.execute("ANALYZE sanctioned_name")
        await connection.execute("DELETE FROM sanctions_import")
        await connection.execute(
            "INSERT INTO sanctions_import (file_date, imported_at, checked_at) VALUES ($1, now(), $2)", file_date, now
        )
        # Until the first import, reports say that the list could not be checked. This comes last, to leave as little
        # time as possible: a report saved from here to the commit says so until it is no longer fresh.
        if before is None:
            await connection.execute(
                """
                DELETE FROM report_cache WHERE report @> '{"results": [{"source": "sanctions", "status": "failed"}]}'
                """
            )
        logger.info("imported %d names of the EU sanctions list of %s", len(names), file_date)
        return file_date


async def fetch_match(pool: asyncpg.Pool, name: str, now: datetime | None = None) -> SourceResult:
    """Return how many organisations on the list have exactly this name, whatever the legal form, and the first few.

    A list that was not compared with the official one for a while makes the result partial.
    """
    # ANAF can give the state of the company with its name, such as "- in insolventa". Such words can also be part of
    # the name, so it is looked up with and without them.
    written = (name, without_status(name), up_to_form(name), before_state(name))
    keys = {search_name(text) for text in written if text is not None}
    searches = [key for key in keys if len(key) >= _MIN_LETTERS]
    try:
        async with (
            pool.acquire(timeout=10) as connection,
            # Both queries see the same data, also if an import finishes meanwhile.
            connection.transaction(isolation="repeatable_read", readonly=True),
        ):
            imported = await connection.fetchrow("SELECT file_date, checked_at FROM sanctions_import", timeout=10)
            references = await connection.fetch(
                "SELECT DISTINCT reference FROM sanctioned_name WHERE search = ANY($1) ORDER BY reference",
                searches,
                timeout=10,
            )
        if imported is None:
            raise LookupError("nothing has been imported")
        # Names that short are not stored. If the company's can be one, "none" would not be an answer.
        if not references and len(searches) < len(keys):
            raise LookupError("the name is too short to compare")
    except Exception as error:
        log_failure(logger, _SOURCE, error)
        return SourceResult(source=_SOURCE, status="failed", facts=[])

    file_date, checked_at = imported["file_date"], imported["checked_at"]

    def fact(key: str, value: str | int, number: int | None = None) -> Fact:
        return Fact(
            id=f"{_SOURCE}.{key}" if number is None else f"{_SOURCE}.{key}.{number}",
            key=key,
            value=value,
            source=_SOURCE,
            source_url=PAGE_URL,
            retrieved_at=checked_at,
            as_of=file_date,
        )

    listed = [fact("reference", row["reference"], number) for number, row in enumerate(references[:_LISTED], 1)]
    return SourceResult(
        source=_SOURCE,
        status="ok",
        facts=[fact("matches", len(references)), *listed],
        partial=(now or datetime.now(UTC)) - checked_at > _OLD_AFTER,
        url=PAGE_URL,
        retrieved_at=checked_at,
        as_of=file_date,
    )
