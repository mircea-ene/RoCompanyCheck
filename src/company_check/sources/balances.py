"""Balance sheets of 2008-2023: the yearly files of the Ministry of Finance, imported from data.gov.ro.

A file has a CUI and figures for each company, and no names. A report reads the years before those that it asks ANAF
for anyway.
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable
from contextlib import aclosing
from datetime import date

import asyncpg
import httpx

from company_check.db import BALANCES_LOCK
from company_check.details import FIGURES as KEYS
from company_check.logs import kind_of
from company_check.models import Fact, Older
from company_check.sources import anaf
from company_check.sources.common import (
    DATA_GOV_RO,
    DATASET_URL,
    LIVE_TIMEOUT_SECONDS,
    ImportFailedError,
    ImportRunningError,
    Resource,
    download,
    fetch_resources,
    log_failure,
)

FIRST_YEAR, LAST_YEAR = 2008, 2023
# ANAF's service has nothing for the years before.
FIRST_LIVE_YEAR = 2019
# The older figures are those of ANAF, from its own yearly files, so their facts are named as ANAF's are.
_FINANCIALS_SOURCE = "anaf_financials"
# The name of the dataset of 2023 is written in another way.
_DATASETS = {year: f"situatii_financiare_{year}" for year in range(FIRST_YEAR, LAST_YEAR)}
_DATASETS[LAST_YEAR] = f"situatii_financiare{LAST_YEAR}"
# Anyone who publishes on data.gov.ro can choose a name, so only this publisher's datasets count.
_PUBLISHER_ID = "f62a6d6d-677e-4815-8b68-56ebc559d6fc"
# The names vary: "WEB_BL_BS_SL_AN2019.txt", "web_uu_2015.txt", "web_2008.txt", "WEB_UU_AN2023 - actualizat". The files
# of other forms of company, such as "web_ong_2019.txt", and the lists of columns, in .csv, do not match.
_NAME = re.compile(r"web(blbssl|uu|ir)?(?:an)?(20\d\d)")
# The kinds of file, as they are stored while importing: listed companies, small ones and the others. For a company in
# more than one, the first counts.
_LISTED, _FULL, _SMALL = 1, 2, 3
_KINDS = {"ir": _LISTED, "blbssl": _FULL, None: _FULL, "uu": _SMALL}
_KIND_NAMES = {_LISTED: "IR", _FULL: "BL_BS_SL", _SMALL: "UU"}

# Which I column has each of KEYS, by the number of columns of the file, with CUI and CAEN. The files that name the
# columns are wrong in some years, so they are not used.
_LAYOUTS = {
    23: (14, 15, 16, 19, 20, 1, 2, 3, 4, 5, 10, 7, 21),
    22: (13, 14, 15, 18, 19, 1, 2, 3, 4, 5, 10, 7, 20),
    21: (12, 13, 14, 17, 18, 1, 2, 3, 4, 5, 10, 7, 19),
}
# A CUI, the CAEN code and whole numbers or blanks, which all fit the columns of the database.
_ROWS = {width: re.compile(rb"\d{1,10},[^,]*(?:,(?:-?\d{1,18})?){%d}" % (width - 2)) for width in _LAYOUTS}
_MAX_CUI = 2**31 - 1

# The largest file had 80 MB, and a line has about 100 bytes.
MAX_FILE_BYTES = 300 * 10**6
_MAX_LINE_BYTES = 10_000
# A year has 600,000 to 900,000 companies. Fewer than this means that a file is missing or broken.
MIN_COMPANIES = 400_000
# An import fails if a year has fewer companies than this share of what the previous import had.
MIN_FRACTION_OF_PREVIOUS = 0.8

logger = logging.getLogger(__name__)


def _parse_name(name: str) -> tuple[int, int, bool, bool] | None:
    """The year, the kind, whether the name says the kind and whether it is of an updated file."""
    plain = name.strip().lower()
    updated = "actualizat" in plain
    plain = re.sub(r"[\s_-]", "", plain.replace("actualizat", "")).removesuffix(".txt")
    match = _NAME.fullmatch(plain)
    return match and (int(match[2]), _KINDS[match[1]], match[1] is not None, updated)


async def _find_files(client: httpx.AsyncClient) -> dict[tuple[int, int], Resource]:
    """The newest edition of the file of each year and kind, in the order of the years.

    A dataset can have new editions of earlier years.
    """
    best: dict[tuple[int, int], tuple[tuple, Resource]] = {}
    for dataset, title in _DATASETS.items():
        for resource in await fetch_resources(client, title, _PUBLISHER_ID):
            if not (parsed := _parse_name(resource.name)):
                continue
            year, kind, named, updated = parsed
            rank = (dataset, updated, named, resource.modified)
            if FIRST_YEAR <= year <= dataset and ((year, kind) not in best or rank > best[year, kind][0]):
                best[year, kind] = rank, resource
    if not best:
        raise ImportFailedError("no file of balance sheets found")
    return {key: resource for key, (_, resource) in sorted(best.items())}


def _width(header: bytes, what: str) -> int:
    cells = header.removeprefix(b"\xef\xbb\xbf").upper().split(b",")
    if len(cells) not in _LAYOUTS or cells != [b"CUI", b"CAEN", *(b"I%d" % n for n in range(1, len(cells) - 1))]:
        raise ImportFailedError(f"{what}: the file has another number of columns, or other ones")
    return len(cells)


def _record(line: bytes, width: int, what: str) -> tuple:
    """The CUI and the figures in the order of KEYS, None for a blank or zero one."""
    fields = line.split(b",")
    if len(fields) != width:
        raise ImportFailedError(f"{what}: a row has another number of columns")
    if not _ROWS[width].fullmatch(line) or (cui := int(fields[0])) > _MAX_CUI:
        raise ImportFailedError(f"{what}: a row has a CUI or a figure that is not a whole number, or is too large")
    return cui, *(int(fields[number + 1] or 0) or None for number in _LAYOUTS[width])


async def _records(client: httpx.AsyncClient, url: str, year: int, kind: int) -> AsyncIterator[tuple]:
    """The rows of a file for the staging table, as it downloads."""
    what = f"a file of {year}"
    rest, width = b"", None
    async with aclosing(download(client, url, DATA_GOV_RO, MAX_FILE_BYTES)) as chunks:
        async for chunk in chunks:
            *lines, rest = (rest + chunk).split(b"\n")
            if len(rest) > _MAX_LINE_BYTES:
                raise ImportFailedError(f"{what}: a line is too long")
            for line in lines:
                line = line.removesuffix(b"\r")
                if width is None:
                    width = _width(line, what)
                    continue
                cui, *figures = _record(line, width, what)
                yield cui, year, *figures, kind
    # A file that was cut off can end in the middle of a figure, which still looks like a row.
    if rest or width is None:
        raise ImportFailedError(f"{what}: the file is cut off")


_COLUMNS = ", ".join(("cui", "year", *KEYS))
# A company can stand twice in a file. Equal rows count once, and if they differ, none of them can be trusted.
_STORE_QUERY = f"""
INSERT INTO balance_sheet ({_COLUMNS})
    SELECT DISTINCT ON (cui) {_COLUMNS}
    FROM (
        SELECT *, count(*) OVER (PARTITION BY cui, kind) AS copies FROM (SELECT DISTINCT * FROM balance_stage) AS once
    ) AS counted
    WHERE copies = 1
    ORDER BY cui, kind
"""


async def import_latest(pool: asyncpg.Pool, client: httpx.AsyncClient, force: bool = False) -> int:
    """Import the balance sheets of every year, unless the same files are already imported. Return the newest year.

    All of it is one transaction: a failed or cancelled import leaves the old data and no staging table.
    """
    async with pool.acquire() as connection, connection.transaction():
        if not await connection.fetchval("SELECT pg_try_advisory_xact_lock($1)", BALANCES_LOCK):
            raise ImportRunningError("another import of balance sheets is running")

        files = await _find_files(client)
        years = sorted({year for year, _ in files})
        if missing := sorted(_DATASETS.keys() - set(years)):
            logger.warning("no file of balance sheets was found for %s", ", ".join(map(str, missing)))
        resources = [f"{year} {kind} {file.id} {file.modified}" for (year, kind), file in files.items()]
        imported = await connection.fetchrow("SELECT resources FROM balance_import")
        if imported and not force:
            if imported["resources"] == resources:
                logger.info("the balance sheets up to %d are already imported", years[-1])
                return years[-1]
            had = {(int(year), int(kind)) for year, kind, *_ in map(str.split, imported["resources"])}
            if lost := sorted(had - files.keys()):
                named = ", ".join(f"{year} {_KIND_NAMES[kind]}" for year, kind in lost)
                raise ImportFailedError(
                    f"files of balance sheets imported before are missing now: {named}. To go on without them, use "
                    "--force"
                )

        rows = await connection.fetch("SELECT year, count(*) FROM balance_sheet GROUP BY year")
        previous = {row["year"]: row["count"] for row in rows}
        await connection.execute(
            "CREATE TEMPORARY TABLE balance_stage (LIKE balance_sheet, kind smallint) ON COMMIT DROP"
        )
        # DELETE, not TRUNCATE: readers keep seeing the old rows until the commit.
        await connection.execute("DELETE FROM balance_sheet")
        total = 0
        # One year at a time, which keeps the sorting small.
        for year in years:
            logger.info("loading the balance sheets of %d", year)
            for (of_year, kind), file in files.items():
                if of_year == year:
                    await connection.copy_records_to_table(
                        "balance_stage",
                        records=_records(client, file.url, year, kind),
                        columns=("cui", "year", *KEYS, "kind"),
                    )
            count = int((await connection.execute(_STORE_QUERY)).rpartition(" ")[2])
            await connection.execute("TRUNCATE balance_stage")
            logger.info("%d: %d companies", year, count)
            before = previous.get(year, 0)
            if count < MIN_COMPANIES or (not force and count < before * MIN_FRACTION_OF_PREVIOUS):
                raise ImportFailedError(f"the new data of {year} is too small: {count} companies, previously {before}")
            total += count

        await connection.execute("ANALYZE balance_sheet")
        await connection.execute("DELETE FROM balance_import")
        await connection.execute("INSERT INTO balance_import VALUES ($1, $2, now())", years, resources)
    logger.info("imported %d balance sheets, from %d to %d", total, years[0], years[-1])
    return years[-1]


# One statement, so that the years and the rows are of the same import. No row: nothing has been imported.
_OLDER_QUERY = """
SELECT i.years, i.imported_at, b.*
FROM balance_import AS i LEFT JOIN balance_sheet AS b ON b.cui = $1 AND b.year < $2
ORDER BY b.year
"""


def _imported_facts(row: asyncpg.Record) -> list[Fact]:
    year = row["year"]
    return [
        Fact(
            id=f"{_FINANCIALS_SOURCE}.{key}.{year}",
            key=key,
            # As ANAF writes a blank figure.
            value=row[key] or 0,
            source=_FINANCIALS_SOURCE,
            source_url=DATASET_URL + _DATASETS[year],
            retrieved_at=row["imported_at"],
            as_of=date(year, 12, 31),
        )
        for key in KEYS
    ]


async def _read_imported(pool: asyncpg.Pool, cui: int, before: int) -> tuple[set[int], list[Fact]]:
    """The imported years, and the company's figures of those before `before`."""
    async with pool.acquire(timeout=10) as connection:
        rows = await connection.fetch(_OLDER_QUERY, cui, before, timeout=10)
    facts = [fact for row in rows if row["year"] is not None for fact in _imported_facts(row)]
    return set(rows[0]["years"] if rows else ()), facts


async def fetch_older(
    pool: asyncpg.Pool, client: httpx.AsyncClient, cui: int, before: int, after: Awaitable | None = None
) -> Older:
    """The company's balance sheets of the years from FIRST_YEAR to `before`, which is not one of them.

    An imported year is read from the table. From FIRST_LIVE_YEAR on, ANAF is asked for a year that is not imported or
    has no row for the company, because the files lack the balance sheets filed after they were made. It is asked once
    `after` is done: it allows one request a second, and the newer years must not wait for these. All of them have one
    time limit: the report waits for these years, which are only for the user.
    """
    imported, facts = set(), []
    try:
        imported, facts = await _read_imported(pool, cui, before)
    except Exception as error:
        log_failure(logger, _FINANCIALS_SOURCE, error)
    missing = [year for year in range(FIRST_YEAR, min(before, FIRST_LIVE_YEAR)) if year not in imported]
    found = {fact.as_of.year for fact in facts}
    live = [year for year in range(FIRST_LIVE_YEAR, before) if year not in found]
    if live and after:
        await after
    # One year at a time, because the answer for several does not say which of them failed.
    answered = set()
    try:
        async with asyncio.timeout(LIVE_TIMEOUT_SECONDS):
            for year in live:
                try:
                    result = await anaf.fetch_financials(client, cui, [year])
                except Exception as error:
                    logger.error("an older balance sheet could not be fetched: %s", kind_of(error))
                    continue
                if result.status != "failed" and not result.partial:
                    answered.add(year)
                    facts += result.facts
    except TimeoutError as error:
        log_failure(logger, _FINANCIALS_SOURCE, error)
    unanswered = [year for year in live if year not in answered]
    # The files have only the standard form. Of a bank or an insurer, say, they have no row and ANAF's answers cannot be
    # read, so without any figure the missing rows of the years before ANAF's prove nothing.
    if unanswered and not facts:
        missing = list(range(FIRST_YEAR, min(before, FIRST_LIVE_YEAR)))
    # Also an imported year: its file alone cannot show that there is no balance sheet.
    missing += unanswered
    return Older(facts=sorted(facts, key=lambda fact: fact.as_of), since=FIRST_YEAR, missing=missing)
