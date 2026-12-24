"""SEAP, the public procurement system: the contracts that companies won, imported from data.gov.ro.

There is one spreadsheet for each quarter. The names of the winners are neither stored nor logged.
"""

import asyncio
import io
import logging
import math
import re
import zipfile
from collections.abc import Iterator
from contextlib import aclosing
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

import asyncpg
import httpx
from pydantic import BaseModel
from python_calamine import CalamineWorkbook

from company_check.cui import InvalidCui, parse_cui
from company_check.models import Award, Awards, SourceResult
from company_check.sources.common import (
    BUYER_LIMIT,
    DATA_GOV_RO,
    DATASET_URL,
    FILE_TIMEOUT_SECONDS,
    NEWEST_AWARDS,
    ImportFailedError,
    ImportRunningError,
    download,
    log_failure,
    request,
)

_SOURCE = "contracts"
DATASET_API_URL = "https://data.gov.ro/api/3/action/package_show"
_DATASET = "achizitii-publice-{year}"
# Anyone who publishes on data.gov.ro can choose a name, so only this publisher's datasets count.
_PUBLISHER_ID = "beacf546-61b3-4211-a447-0d20ec8e01f4"
# Older files have another layout.
FIRST_YEAR, FIRST_QUARTER = 2024, "2024-Q4"
# The names vary: "Contracte T IV", "Contracte T1 2025", "Raport Contracte publicate T II 2024".
_FILE_NAME = re.compile(
    r"(?:raport )?contracte(?: publicate)?(?: [iî]n seap)? t ?(iv|i{1,3}|[1-4])(?: (\d{4}))?", re.IGNORECASE
)
# What else may hold contracts: a second part, or a quarter written in another way. Files about changes do not.
_LIKE_CONTRACTS = re.compile(r"(?!date din modificare contract)(?:(?:raport )?contract|.*contracte)")
_MENTIONED_QUARTER = re.compile(r"\bt(?:rim[a-z]*)? ?(iv|i{1,3}|[1-4])\b")
_QUARTERS = {"i": 1, "ii": 2, "iii": 3, "iv": 4}

# A quarter without a file is missing from this long after its end. Most files came within a month, one after 63 days.
_PUBLISHED_AFTER = timedelta(days=45)

# The largest file had 22 MB and 538 MB unpacked, with 15 files in it. Far more could use up the memory of the bot.
MAX_FILE_BYTES = 100 * 10**6
MAX_UNPACKED_BYTES = 1_500 * 10**6
MAX_MEMBERS = 100
_CHUNK_BYTES = 2**20

COLUMNS = (
    "CUI ofertant castigator",
    "CUI autoritate contractanta",
    "Autoritate contractanta",
    "Numar contract",
    "Data contract",
    "Incheiat prin",
    "Valoare contract (RON)",
    "Numar anunt atribuire",
    "Denumire CPV",
)
_KINDS = {"Fara acord cadru": "contract", "Cu acord cadru": "framework", "Cu acord cadru subsecvent": "call_off"}
# Numbers of other countries have other letters before them, or some after them.
_CUI = re.compile(r"\s*(?:RO?)?[\s.:-]*([0-9]+)[\s.,;]*", re.IGNORECASE)
_MAX_BIGINT = 2**63 - 1

# An import fails above this share of unreadable rows in a file,
MAX_BAD_FRACTION = 0.01
# above this share of rows without a Romanian CUI, which is 0.1 to 0.4% in the real files: the CUIs are then written in
# a way that is not understood. In fewer rows than this, a few foreign companies could be that many.
MAX_FOREIGN_FRACTION = 0.05
_MIN_ROWS_FOR_FRACTION = 100
# or if it has fewer contracts than this share of the previous import.
MIN_FRACTION_OF_PREVIOUS = 0.8

# Any fixed number other than those of the registry import and the tables.
_IMPORT_LOCK = 7_301_003

logger = logging.getLogger(__name__)


class _Resource(BaseModel):
    id: str
    name: str
    url: str
    created: str
    last_modified: str | None = None

    @property
    def modified(self) -> str:
        """When the file was last changed, in a form that sorts by time."""
        return self.last_modified or self.created


class _Organization(BaseModel):
    id: str


class _Dataset(BaseModel):
    resources: list[_Resource]
    organization: _Organization | None = None


class _Answer(BaseModel):
    result: _Dataset


def _plain(name: str) -> str:
    return re.sub(r"[\W_]+", " ", name).strip().lower()


def _quarter(name: str, year: int) -> str | None:
    """The quarter in the name of a file from the dataset of this year. None: it is not a whole file of contracts."""
    match = _FILE_NAME.fullmatch(_plain(name))
    if match is None or (match[2] and int(match[2]) != year):
        return None
    return f"{year}-Q{_QUARTERS.get(match[1]) or match[1]}"


def _mentioned_quarters(name: str, year: int) -> set[str]:
    """The quarters that a name seems to be about, although it cannot be read for certain."""
    plain = _plain(name)
    years = re.findall(r"\b20\d\d\b", plain)
    if years and str(year) not in years:
        return set()
    return {f"{year}-Q{_QUARTERS.get(number) or number}" for number in _MENTIONED_QUARTER.findall(plain)}


async def _resources(client: httpx.AsyncClient, year: int) -> list[_Resource]:
    """The files published for a year, or none if there is no such dataset."""
    name = _DATASET.format(year=year)
    try:
        body = await request(
            client,
            "GET",
            DATASET_API_URL,
            request_timeout=FILE_TIMEOUT_SECONDS,
            params={"id": name},
            follow_redirects=False,
        )
    except httpx.HTTPStatusError as error:
        if error.response.status_code == httpx.codes.NOT_FOUND:
            return []
        raise
    dataset = _Answer.model_validate_json(body).result
    if not dataset.organization or dataset.organization.id != _PUBLISHER_ID:
        logger.warning("the dataset %s is of another publisher and is not used", name)
        return []
    return dataset.resources


async def _find_files(client: httpx.AsyncClient, today: date) -> tuple[dict[str, _Resource], set[str]]:
    """The newest file of contracts for each quarter, in the order of the quarters, and the quarters that seem to have
    another file, such as a second part, whose name cannot be read."""
    found: dict[str, _Resource] = {}
    incomplete: set[str] = set()
    unreadable = 0
    current = _quarter_of(today)
    for year in range(FIRST_YEAR, today.year + 1):
        for resource in await _resources(client, year):
            quarter = _quarter(resource.name, year)
            if quarter and quarter <= current:
                if quarter >= FIRST_QUARTER and (quarter not in found or resource.modified > found[quarter].modified):
                    found[quarter] = resource
            elif _LIKE_CONTRACTS.match(_plain(resource.name)):
                mentioned = _mentioned_quarters(resource.name, year)
                if mentioned and max(mentioned) < FIRST_QUARTER:
                    continue
                unreadable += 1
                incomplete |= {quarter for quarter in mentioned if FIRST_QUARTER <= quarter <= current}
    if unreadable:
        logger.warning("%d files of contracts have a name whose quarter could not be read", unreadable)
    if not found:
        raise ImportFailedError("no file of public contracts found")
    return dict(sorted(found.items())), incomplete


def _quarter_of(day: date) -> str:
    return f"{day.year}-Q{(day.month + 2) // 3}"


def _expected(newest: str, today: date) -> set[str]:
    """The quarters whose files should be there by now, if `newest` is the newest one that is."""
    # Every quarter before this one ended at least that long ago.
    unsettled = _quarter_of(today - _PUBLISHED_AFTER + timedelta(days=1))
    quarters = [f"{year}-Q{number}" for year in range(FIRST_YEAR, today.year + 1) for number in range(1, 5)]
    return {quarter for quarter in quarters if FIRST_QUARTER <= quarter < max(unsettled, newest)}


def _missing(found: dict[str, _Resource], incomplete: set[str], today: date) -> list[str]:
    """The quarters that were not imported, or not completely, although their files should be there by now."""
    return sorted((_expected(max(found), today) - found.keys()) | incomplete)


def _text(value: object) -> str:
    """The text of a cell. Where the sheet made a number or a date of it, as near as possible to what was written."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, date):
        value = f"{value:%d.%m.%Y}"
    text = str(value).strip()
    # Postgres text cannot hold a NUL character.
    if "\x00" in text:
        raise ValueError
    return text


def _cui_digits(value: object) -> str | None:
    match = _CUI.fullmatch(_text(value))
    return match[1] if match else None


def winner_cui(value: object) -> int | None:
    """The CUI of a Romanian winner, or None for anything else, such as the number of a company from elsewhere."""
    try:
        return parse_cui(_cui_digits(value) or "")
    except (InvalidCui, ValueError):
        return None


def _bigint(number: int) -> int:
    if not 0 <= number <= _MAX_BIGINT:
        raise ValueError
    return number


def _value(value: object) -> int | None:
    """An amount in whole lei. None: the file does not give it."""
    if value == "":
        return None
    if not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError
    return _bigint(int(Decimal(str(value)).to_integral_value(ROUND_HALF_UP)))


def _record(winner, buyer_cui, buyer, number, signed, kind, value, notice, subject) -> tuple | None:
    """A row for the staging table, or None without a Romanian winner. ValueError: the row is unreadable."""
    if kind not in _KINDS or not isinstance(signed, date):
        raise ValueError
    signed = signed.date() if isinstance(signed, datetime) else signed
    buyer_number = _bigint(int(_cui_digits(buyer_cui) or -1))
    amount = _value(value)
    texts = _text(buyer), _text(number), _text(notice), _text(subject)
    cui = winner_cui(winner)
    if cui is None:
        return None
    return cui, buyer_number, texts[0], texts[1], signed, _KINDS[kind], amount, texts[2], texts[3]


def _check_unpacked_size(content: bytes, quarter: str) -> None:
    """Refuse a file that is far larger than any so far, before the library unpacks it.

    The bytes are counted, because the sizes that a file states about itself can be false.
    """
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        members = archive.infolist()
        if len(members) > MAX_MEMBERS:
            raise ImportFailedError(f"{quarter}: the file is too large: {len(members)} files in it")
        size = 0
        for member in members:
            # Python unpacks other kinds without a limit for each chunk, and no spreadsheet uses them.
            if member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise ImportFailedError(f"{quarter}: the file is packed in an unknown way")
            # Python stops at the stated size, so state more than is allowed.
            member.file_size = MAX_UNPACKED_BYTES + _CHUNK_BYTES
            with archive.open(member) as unpacked:
                while chunk := unpacked.read(_CHUNK_BYTES):
                    size += len(chunk)
                    if size > MAX_UNPACKED_BYTES:
                        raise ImportFailedError(
                            f"{quarter}: the file is too large: more than {MAX_UNPACKED_BYTES} bytes unpacked"
                        )


def _contract_rows(content: bytes, quarter: str) -> Iterator[list]:
    """The needed cells of each row, from every sheet with contracts: a file can continue on a second one."""
    workbook = CalamineWorkbook.from_filelike(io.BytesIO(content))
    for name in workbook.sheet_names:
        rows = workbook.get_sheet_by_name(name).iter_rows()
        header = [str(cell).strip() for cell in next(rows, [])]
        missing = [column for column in COLUMNS if column not in header]
        if missing and len(header) < len(COLUMNS):
            # Too narrow for contracts: a legend, or an empty sheet.
            continue
        if missing:
            raise ImportFailedError(f"{quarter}: a sheet has no column {', '.join(missing)}")
        positions = [header.index(column) for column in COLUMNS]
        for row in rows:
            yield [row[position] for position in positions]


def _read(content: bytes, quarter: str) -> list[tuple]:
    """The contracts in a file, with the repeated ones. It takes seconds, so it must not run in the event loop."""
    records: list[tuple] = []
    total = bad = foreign = 0
    try:
        _check_unpacked_size(content, quarter)
        for cells in _contract_rows(content, quarter):
            total += 1
            try:
                record = _record(*cells)
            except ValueError:
                bad += 1
                continue
            if record is None:
                foreign += 1
            else:
                records.append(record)
    except ImportFailedError:
        raise
    # A fault inside the library is not an Exception, and would stop the bot.
    except BaseException as error:
        raise ImportFailedError(f"{quarter}: the file cannot be read ({type(error).__name__})") from None
    logger.info(
        "%s: %d rows read, %d kept, %d without the CUI of a Romanian company", quarter, total, len(records), foreign
    )
    if not total:
        raise ImportFailedError(f"{quarter}: the file has no contracts")
    if bad:
        logger.warning("%s: %d unreadable rows", quarter, bad)
        if bad > total * MAX_BAD_FRACTION:
            raise ImportFailedError(f"{quarter}: {bad} of {total} rows are unreadable")
    if not records:
        raise ImportFailedError(f"{quarter}: no row has the CUI of a Romanian company")
    if total >= _MIN_ROWS_FOR_FRACTION and foreign > total * MAX_FOREIGN_FRACTION:
        raise ImportFailedError(f"{quarter}: {foreign} of {total} rows have no CUI of a Romanian company")
    return records


async def _stage(connection: asyncpg.Connection, client: httpx.AsyncClient, quarter: str, url: str) -> None:
    """Load one file. Its content and rows are freed on return, before the next file."""
    logger.info("loading the contracts of %s", quarter)
    async with aclosing(download(client, url, DATA_GOV_RO, MAX_FILE_BYTES)) as chunks:
        content = b"".join([chunk async for chunk in chunks])
    # Cancelling ends the import at once, but not the thread: it reads this file to its end, and the result is dropped.
    records = await asyncio.to_thread(_read, content, quarter)
    await connection.copy_records_to_table("seap_stage", records=records)


async def _replace(connection: asyncpg.Connection) -> int:
    """Put the staged contracts in the place of the old ones. Return how many there are."""
    # DELETE, not TRUNCATE: readers keep seeing the old rows until the commit.
    await connection.execute("DELETE FROM seap_contract")
    # A contract has a row for each lot and partner, and can be in several files.
    await connection.execute(
        """
        INSERT INTO seap_contract (cui, buyer_cui, buyer, number, signed, kind, value, notice, subject)
            SELECT DISTINCT ON (cui, buyer_cui, number, signed, notice)
                cui, buyer_cui, buyer, number, signed, kind, value, notice, subject
            FROM seap_stage
            ORDER BY cui, buyer_cui, number, signed, notice, value DESC NULLS LAST, kind, subject, buyer
        """
    )
    await connection.execute("ANALYZE seap_contract")
    return await connection.fetchval("SELECT count(*) FROM seap_contract")


def _warn_of(missing: list[str]) -> None:
    if missing:
        logger.warning("no complete file of public contracts was found for %s", ", ".join(missing))


async def import_latest(
    pool: asyncpg.Pool, client: httpx.AsyncClient, force: bool = False, today: date | None = None
) -> str:
    """Import the contracts of every quarter, unless the same files are already imported. Return the newest quarter.

    All of it is one transaction: a failed or cancelled import leaves the old data and no staging table.
    """
    today = today or datetime.now(ZoneInfo("Europe/Bucharest")).date()
    async with pool.acquire() as connection, connection.transaction():
        if not await connection.fetchval("SELECT pg_try_advisory_xact_lock($1)", _IMPORT_LOCK):
            raise ImportRunningError("another import of public contracts is running")

        files, incomplete = await _find_files(client, today)
        missing = _missing(files, incomplete, today)
        first, last = min(files), max(files)
        resources = [f"{resource.id} {resource.modified}" for resource in files.values()]
        imported = await connection.fetchrow("SELECT last_quarter, resources FROM seap_import")
        if imported and not force:
            if imported["resources"] == resources:
                # More quarters can be missing than at the import, because time has passed.
                await connection.execute("UPDATE seap_import SET missing = $1 WHERE missing <> $1", missing)
                _warn_of(missing)
                logger.info("the public contracts up to %s are already imported", last)
                return last
            if last < imported["last_quarter"]:
                raise ImportFailedError(
                    f"the newest contracts found are of {last}, but those of {imported['last_quarter']} are already "
                    "imported: to go back to the older ones, use --force"
                )
        _warn_of(missing)

        await connection.execute("CREATE TEMPORARY TABLE seap_stage (LIKE seap_contract) ON COMMIT DROP")
        for quarter, resource in files.items():
            await _stage(connection, client, quarter, resource.url)

        logger.info("replacing the public contracts")
        previous = await connection.fetchval("SELECT count(*) FROM seap_contract")
        count = await _replace(connection)
        if count < previous * MIN_FRACTION_OF_PREVIOUS:
            raise ImportFailedError(f"the new data is too small: {count} contracts, previously {previous}")
        await connection.execute("DELETE FROM seap_import")
        await connection.execute(
            """
            INSERT INTO seap_import (first_quarter, last_quarter, dataset_url, imported_at, missing, resources)
            VALUES ($1, $2, $3, now(), $4, $5)
            """,
            first,
            last,
            DATASET_URL + _DATASET.format(year=last[:4]),
            missing,
            resources,
        )
        # Until the first import, reports say that the contracts could not be checked. This comes last, to leave as
        # little time as possible: a report saved from here to the commit says so until it is no longer fresh.
        if not imported:
            await connection.execute(
                """
                DELETE FROM report_cache
                WHERE report @> '{"results": [{"source": "contracts", "status": "failed"}]}'
                """
            )
    logger.info("imported %d public contracts, from %s to %s", count, first, last)
    return last


_COUNTS_QUERY = """
SELECT i.first_quarter, i.last_quarter, i.dataset_url, i.imported_at, i.missing, c.*
FROM seap_import i, LATERAL (
    SELECT count(*) FILTER (WHERE kind = 'contract') AS contracts,
        count(*) FILTER (WHERE kind = 'framework') AS frameworks,
        count(*) FILTER (WHERE kind = 'call_off') AS call_offs,
        count(DISTINCT buyer_cui) AS buyers
    FROM seap_contract WHERE cui = $1
) c
"""
# A date in the future is a typing error, so it comes last.
_NEWEST_QUERY = """
SELECT left(buyer, $3) AS buyer, signed, kind, value FROM seap_contract WHERE cui = $1
ORDER BY signed > $2, signed DESC, buyer, number, notice LIMIT $4
"""


def _last_day(quarter: str) -> date:
    year, number = int(quarter[:4]), int(quarter[-1])
    return date(year + number // 4, number * 3 % 12 + 1, 1) - timedelta(days=1)


async def fetch_contracts(pool: asyncpg.Pool, cui: int, today: date | None = None) -> SourceResult:
    """Return how many contracts the company won in the imported quarters, and the newest of them."""
    today = today or datetime.now(ZoneInfo("Europe/Bucharest")).date()
    try:
        # Both queries see the same data, also if an import finishes meanwhile.
        async with (
            pool.acquire(timeout=10) as connection,
            connection.transaction(isolation="repeatable_read", readonly=True),
        ):
            found = await connection.fetchrow(_COUNTS_QUERY, cui, timeout=10)
            newest = await connection.fetch(_NEWEST_QUERY, cui, today, BUYER_LIMIT, NEWEST_AWARDS, timeout=10)
        if not found:
            raise LookupError("nothing has been imported")
    except Exception as error:
        log_failure(logger, _SOURCE, error)
        return SourceResult(source=_SOURCE, status="failed", facts=[])

    # Imports that fail do not update what is missing, so the quarters that should have come since are added here.
    last = found["last_quarter"]
    missing = sorted({*found["missing"], *(quarter for quarter in _expected(last, today) if quarter > last)})
    awards = Awards(
        contracts=found["contracts"],
        frameworks=found["frameworks"],
        call_offs=found["call_offs"],
        buyers=found["buyers"],
        newest=[Award(row["buyer"], row["signed"], row["value"], "RON", row["kind"], None) for row in newest],
        since=found["first_quarter"],
        until=last,
        missing=missing,
    )
    return SourceResult(
        source=_SOURCE,
        status="ok" if awards.total else "not_found",
        facts=[],
        partial=bool(missing),
        url=found["dataset_url"],
        retrieved_at=found["imported_at"],
        as_of=_last_day(last),
        awards=awards,
    )
