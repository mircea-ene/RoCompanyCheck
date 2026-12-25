"""Balance sheets of 2008-2025: the yearly files of the Ministry of Finance, imported from data.gov.ro.

A file has a CUI, the code of its activity and figures for each company, and no names. A report reads the years before
those that it asks ANAF for anyway. The newest years also tell how the companies of each activity did.
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable
from contextlib import aclosing
from datetime import date

import asyncpg
import httpx

from company_check.db import BALANCES_LOCK, forget_not_compared
from company_check.details import FIGURES as KEYS
from company_check.logs import kind_of
from company_check.models import Fact, Industry, Measure, Older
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
from company_check.sources.onrc import fetch_activity_names

FIRST_YEAR, LAST_YEAR = 2008, 2025
# ANAF's service has nothing for the years before.
FIRST_LIVE_YEAR = 2019
# The older figures are those of ANAF, from its own yearly files, so their facts are named as ANAF's are.
_FINANCIALS_SOURCE = "anaf_financials"
# The names of the datasets from 2023 on are written in other ways. There is also an earlier edition of 2024.
_DATASETS = {year: f"situatii_financiare_{year}" for year in range(FIRST_YEAR, 2023)}
_DATASETS |= {2023: "situatii_financiare2023", 2024: "situatii_financiare_2024_actualizat", 2025: "sitfin2025_act2026"}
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
# 111 stands for 0111. Older years can have something else, or nothing.
_CAEN = re.compile(rb"\d{3,4}")
# Stored after each file of an import. Without it the import lacks what this version keeps, and is made again.
_KEPT = "caen"

# The largest file had 80 MB, and a line has about 100 bytes.
MAX_FILE_BYTES = 300 * 10**6
_MAX_LINE_BYTES = 10_000
# A year has 600,000 to 900,000 companies. Fewer than this means that a file is missing or broken.
MIN_COMPANIES = 400_000
# An import fails if a year has fewer companies than this share of what the previous import had.
MIN_FRACTION_OF_PREVIOUS = 0.8

# A company is compared with the others of its code if at least this many have the measure, or else with those that
# share its first three digits, or two.
MIN_PEERS = 30
# The newest imported year and the two before it have industries.
_INDUSTRY_YEARS = 3
# For the whole list of the names of the activities, which is fetched after the balance sheets are loaded.
NAMES_TIMEOUT_SECONDS = 60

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
    """The CUI, the figures in the order of KEYS, None for a blank or zero one, and the CAEN code."""
    fields = line.split(b",")
    if len(fields) != width:
        raise ImportFailedError(f"{what}: a row has another number of columns")
    if not _ROWS[width].fullmatch(line) or (cui := int(fields[0])) > _MAX_CUI:
        raise ImportFailedError(f"{what}: a row has a CUI or a figure that is not a whole number, or is too large")
    caen = int(fields[1]) if _CAEN.fullmatch(fields[1]) else None
    return cui, *(int(fields[number + 1] or 0) or None for number in _LAYOUTS[width]), caen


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
                cui, *figures, caen = _record(line, width, what)
                yield cui, year, *figures, caen, kind
    # A file that was cut off can end in the middle of a figure, which still looks like a row.
    if rest or width is None:
        raise ImportFailedError(f"{what}: the file is cut off")


_COLUMNS = ", ".join(("cui", "year", *KEYS))
# A company can stand twice in a file. Equal rows count once, and if their figures differ, none of them can be trusted.
# If only their codes differ, the figures count and the code is not known.
_STORE_QUERY = f"""
INSERT INTO balance_sheet ({_COLUMNS}, caen)
    SELECT DISTINCT ON (cui) {_COLUMNS}, caen
    FROM (
        SELECT {_COLUMNS}, kind, CASE WHEN min(caen) = max(caen) THEN min(caen) END AS caen,
            count(*) OVER (PARTITION BY cui, kind) AS copies
        FROM balance_stage GROUP BY {_COLUMNS}, kind
    ) AS counted
    WHERE copies = 1
    ORDER BY cui, kind
"""


def _ratio(top: str, bottom: str, scale: int = 1000) -> str:
    """Rounded, as a whole number. A tiny divisor can give one that is too large for the column: it is cut there."""
    largest = 2**63 - 1
    return f"greatest(least(round({scale}::numeric * ({top}) / ({bottom})), {largest}), -{largest})::bigint"


_ASSETS = "coalesce(b.fixed_assets, 0) + coalesce(b.current_assets, 0)"
# What each measure is, and when a company has it, apart from having revenue. `p` is the year before.
_MEASURES = {
    "margin": (_ratio("coalesce(b.net_profit, 0) - coalesce(b.net_loss, 0)", "b.net_revenue"), "true"),
    "growth": (_ratio("b.net_revenue - p.net_revenue", "p.net_revenue"), "p.net_revenue > 0"),
    "debt_ratio": (_ratio("coalesce(b.total_debt, 0)", _ASSETS), f"{_ASSETS} > 0"),
    "revenue_per_employee": (_ratio("b.net_revenue", "b.employees", scale=1), "b.employees > 0"),
}
_MEASURE_COLUMNS = ", ".join(
    f"CASE WHEN b.net_revenue > 0 AND {when} THEN {value} END AS {measure}"
    for measure, (value, when) in _MEASURES.items()
)
_MEASURED = f"""
SELECT b.cui, b.year, lpad(b.caen::text, 4, '0') AS code, {_MEASURE_COLUMNS}
FROM balance_sheet AS b LEFT JOIN balance_sheet AS p ON p.cui = b.cui AND p.year = b.year - 1
"""
# The quartiles of one year, of every code and of its first three and two digits.
_INDUSTRY_QUERY = f"""
WITH company AS ({_MEASURED} WHERE b.year = $1::smallint AND b.caen IS NOT NULL AND b.net_revenue > 0)
INSERT INTO industry (year, caen, measure, companies, low, middle, high)
    SELECT $1, code, measure, companies, quartiles[1], quartiles[2], quartiles[3]
    FROM (
        SELECT left(c.code, l.digits) AS code, m.measure, count(*) AS companies,
            percentile_disc(ARRAY[0.25, 0.5, 0.75]) WITHIN GROUP (ORDER BY m.value) AS quartiles
        FROM company AS c
            CROSS JOIN generate_series(2, 4) AS l (digits)
            CROSS JOIN LATERAL (VALUES {", ".join(f"('{m}', c.{m})" for m in _MEASURES)}) AS m (measure, value)
        WHERE m.value IS NOT NULL
        GROUP BY 1, 2
        HAVING count(*) >= $2::int
    ) AS grouped
"""


async def _store_industries(connection: asyncpg.Connection, years: list[int]) -> None:
    await connection.execute("DELETE FROM industry")
    # The sorting is much faster in memory.
    await connection.execute("SET LOCAL work_mem = '256MB'")
    for year in years:
        if year > years[-1] - _INDUSTRY_YEARS:
            logger.info("comparing the industries of %d", year)
            await connection.execute(_INDUSTRY_QUERY, year, MIN_PEERS)


async def _fetch_names(client: httpx.AsyncClient) -> dict[int, str]:
    """The names of the activities, or none if they cannot be read: they are not worth failing the import for."""
    try:
        async with asyncio.timeout(NAMES_TIMEOUT_SECONDS):
            return await fetch_activity_names(client)
    except Exception as error:
        logger.warning("the names of the activities could not be read: %s", kind_of(error))
        return {}


async def _store_names(connection: asyncpg.Connection, client: httpx.AsyncClient, force: bool) -> None:
    """Replace the names of the activities, unless there is no list or it is much shorter than the stored one."""
    if not (names := await _fetch_names(client)):
        return
    previous = await connection.fetchval("SELECT count(*) FROM caen_name")
    if not force and len(names) < previous * MIN_FRACTION_OF_PREVIOUS:
        logger.warning(
            "the new list of the names of the activities is too small: %d names, previously %d. To take it anyway, "
            "import the balance sheets with --force",
            len(names),
            previous,
        )
        return
    await connection.execute("DELETE FROM caen_name")
    await connection.copy_records_to_table("caen_name", records=names.items(), columns=("caen", "name"))


def _log_lost_kinds(files: dict[tuple[int, int], Resource], newest: int) -> None:
    """Warn of a kind of file that one of the newest years lacks, but the year before it has."""
    for year in range(newest - _INDUSTRY_YEARS + 1, newest + 1):
        kinds = {kind for of_year, kind in files if of_year == year}
        before = {kind for of_year, kind in files if of_year == year - 1}
        # A year without any file is logged as missing.
        if kinds and (lacking := sorted(before - kinds)):
            named = ", ".join(_KIND_NAMES[kind] for kind in lacking)
            logger.warning("no %s file of balance sheets was found for %d, as there is for %d", named, year, year - 1)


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
        _log_lost_kinds(files, years[-1])
        resources = [f"{year} {kind} {file.id} {file.modified} {_KEPT}" for (year, kind), file in files.items()]
        imported = await connection.fetchrow("SELECT resources FROM balance_import")
        if imported and not force:
            if imported["resources"] == resources:
                # They could not be read when the balance sheets were imported.
                if not await connection.fetchval("SELECT EXISTS (SELECT FROM caen_name)"):
                    await _store_names(connection, client, force)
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
                        columns=("cui", "year", *KEYS, "caen", "kind"),
                    )
            count = int((await connection.execute(_STORE_QUERY)).rpartition(" ")[2])
            await connection.execute("TRUNCATE balance_stage")
            logger.info("%d: %d companies", year, count)
            before = previous.get(year, 0)
            if count < MIN_COMPANIES or (not force and count < before * MIN_FRACTION_OF_PREVIOUS):
                raise ImportFailedError(f"the new data of {year} is too small: {count} companies, previously {before}")
            total += count

        await connection.execute("ANALYZE balance_sheet")
        await _store_industries(connection, years)
        await _store_names(connection, client, force)
        await connection.execute("DELETE FROM balance_import")
        await connection.execute("INSERT INTO balance_import VALUES ($1, $2, now())", years, resources)
        await forget_not_compared(connection)
    logger.info("imported %d balance sheets, from %d to %d", total, years[0], years[-1])
    return years[-1]


async def lacks_kept(pool: asyncpg.Pool) -> bool:
    """Whether the stored import was made before this version, and so lacks something that it keeps."""
    resources = await pool.fetchval("SELECT resources FROM balance_import", timeout=10)
    return any(not resource.endswith(f" {_KEPT}") for resource in resources or ())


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


# The company's newest year of those with industries, with each group it belongs to. One statement, so that all is of
# the same import.
_INDUSTRY_OF_QUERY = f"""
WITH company AS (
    {_MEASURED}
    WHERE b.cui = $1 AND b.year > (SELECT years[cardinality(years)] FROM balance_import) - {_INDUSTRY_YEARS}
    ORDER BY b.year DESC LIMIT 1
)
SELECT c.*, n.name, i.caen AS compared, i.measure, i.companies, i.low, i.middle, i.high
FROM company AS c
    LEFT JOIN caen_name AS n ON n.caen = c.code::smallint
    LEFT JOIN industry AS i ON i.year = c.year AND i.caen IN (c.code, left(c.code, 3), left(c.code, 2))
ORDER BY length(i.caen)
"""


async def has_industries(pool: asyncpg.Pool) -> bool:
    """Whether the import has left any industry to compare with."""
    async with pool.acquire(timeout=10) as connection:
        return await connection.fetchval("SELECT EXISTS (SELECT FROM industry)", timeout=10)


async def fetch_industry(pool: asyncpg.Pool, cui: int) -> Industry | None:
    """How the company compares in its newest imported year, if that is one with industries.

    None: it has no balance sheet in such a year, or the newest one has no CAEN code.
    """
    async with pool.acquire(timeout=10) as connection:
        rows = await connection.fetch(_INDUSTRY_OF_QUERY, cui, timeout=10)
    if not rows or rows[0]["code"] is None:
        return None
    company = rows[0]
    # The rows go from the widest group to the narrowest, which counts.
    groups = {row["measure"]: row for row in rows if row["measure"] is not None}
    measures = {}
    for measure in _MEASURES:
        if (value := company[measure]) is None:
            continue
        if group := groups.get(measure):
            quartiles = group["low"], group["middle"], group["high"]
            measures[measure] = Measure(value, *quartiles, len(group["compared"]), group["companies"])
        else:
            measures[measure] = Measure(value)
    return Industry(year=company["year"], caen=company["code"], name=company["name"], **measures)
