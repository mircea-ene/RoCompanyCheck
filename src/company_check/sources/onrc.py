"""ONRC, the trade registry: company status codes, names and legal representatives, imported from data.gov.ro.

The files are published about monthly. The names of representatives are never logged, not even in errors.
"""

import logging
import re
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from datetime import date, datetime
from zoneinfo import ZoneInfo

import asyncpg
import httpx
from pydantic import BaseModel

from company_check.cui import InvalidCui, parse_cui
from company_check.db import NAME_INDEXES, REGISTRY_LOCK
from company_check.models import Fact, Representative, Representatives, SourceResult
from company_check.names import fold_upper, search_name
from company_check.rules import DEREGISTERED, OPERATING
from company_check.sources.common import (
    DATA_GOV_RO,
    DATASET_URL,
    FILE_TIMEOUT_SECONDS,
    ImportFailedError,
    ImportRunningError,
    Organization,
    download,
    log_failure,
    request,
)

SEARCH_URL = "https://data.gov.ro/api/3/action/package_search"
_SOURCE = "registry"
# Anyone who publishes on data.gov.ro can copy a title, so only the trade registry's own datasets count.
_PUBLISHER_ID = "16c83dbe-5a2b-466b-abda-7722354b665c"
_PUBLISHER_FILTER = "organization:onrc"

# The dataset is chosen by its title and the date in it: other ONRC datasets have similar words.
_FIRMS_QUERY = "Firme înregistrate la Registrul Comerțului"
_FIRMS_TITLE = re.compile(r"Firme înregistrate la Registrul Comerțului până la data de (\d\d\.\d\d\.\d{4})")
_CODES_QUERY = "Nomenclatoare stării firmei"
_CODES_TITLE = re.compile(
    r"Nomenclatoare utilizate în decodificarea stării firmei, a obiectului de activitate și a versiunii CAEN"
    r" - (\d\d\.\d\d\.\d{4})"
)
_FIRMS_FILE = "od_firme.csv"
_STATUS_FILE = "od_stare_firma.csv"
_NAMES_FILE = "n_stare_firma.csv"
_PEOPLE_FILE = "od_reprezentanti_legali.csv"
_ACTIVITIES_FILE = "n_caen.csv"
# The editions of CAEN that companies use.
_CAEN_EDITIONS = ("2", "3")

# Forms of a natural person trading under their own name.
_NATURAL_PERSON_FORMS = frozenset({"PF", "PFA", "II", "IF", "AF"})

# An import fails above this share of unreadable lines in a file,
MAX_BAD_FRACTION = 0.01
# or if it has fewer companies, statuses, names or representatives than this share of the previous import.
MIN_FRACTION_OF_PREVIOUS = 0.5
_PROGRESS_LINES = 500_000
# Longer names, of which the file has none, would not fit in an index.
_MAX_NAME = 500

# How many of a company's representatives are named.
_NAMED_PEOPLE = 10

_UNKNOWN_STATUS = "cod necunoscut"

# The abbreviations used on number plates. The county in a registration number is no substitute: new numbers have none,
# and a company that moves can keep its number.
_COUNTIES = dict(
    pair.split("=")
    for pair in (
        "ALBA=AB,ARAD=AR,ARGES=AG,BACAU=BC,BIHOR=BH,BISTRITA NASAUD=BN,"
        "BOTOSANI=BT,BRAILA=BR,BRASOV=BV,BUCURESTI=B,BUZAU=BZ,CALARASI=CL,"
        "CARAS SEVERIN=CS,CLUJ=CJ,CONSTANTA=CT,COVASNA=CV,DAMBOVITA=DB,DOLJ=DJ,"
        "GALATI=GL,GIURGIU=GR,GORJ=GJ,HARGHITA=HR,HUNEDOARA=HD,IALOMITA=IL,"
        "IASI=IS,ILFOV=IF,MARAMURES=MM,MEHEDINTI=MH,MURES=MS,NEAMT=NT,"
        "OLT=OT,PRAHOVA=PH,SALAJ=SJ,SATU MARE=SM,SIBIU=SB,SUCEAVA=SV,"
        "TELEORMAN=TR,TIMIS=TM,TULCEA=TL,VALCEA=VL,VASLUI=VS,VRANCEA=VN"
    ).split(",")
)

logger = logging.getLogger(__name__)


class _Resource(BaseModel):
    name: str
    url: str


class _Dataset(BaseModel):
    name: str
    title: str
    resources: list[_Resource]
    organization: Organization | None = None


class _SearchResult(BaseModel):
    results: list[_Dataset]


class _SearchAnswer(BaseModel):
    result: _SearchResult


def _title_date(title: str, pattern: re.Pattern) -> date | None:
    if match := pattern.fullmatch(title.strip()):
        try:
            return datetime.strptime(match[1], "%d.%m.%Y").date()
        except ValueError:
            return None
    return None


async def _find_dataset(client: httpx.AsyncClient, query: str, title: re.Pattern, today: date) -> tuple[date, _Dataset]:
    """Return ONRC's dataset with the latest date in its title, not counting future dates, and that date."""
    body = await request(
        client,
        "GET",
        SEARCH_URL,
        request_timeout=FILE_TIMEOUT_SECONDS,
        params={"q": query, "fq": _PUBLISHER_FILTER, "sort": "metadata_modified desc", "rows": 100},
        follow_redirects=False,
    )
    dated = [
        (_title_date(dataset.title, title), dataset)
        for dataset in _SearchAnswer.model_validate_json(body).result.results
        if dataset.organization and dataset.organization.id == _PUBLISHER_ID
    ]
    # Includes ONRC's other datasets and older title forms. A jump in this number shows a changed title.
    logger.info("%d ONRC dataset titles could not be read", sum(day is None for day, _ in dated))
    valid = [(day, dataset) for day, dataset in dated if day and day <= today]
    if not valid:
        raise ImportFailedError(f"no dataset of ONRC with a usable title and date found for {query!r}")
    return max(valid, key=lambda pair: pair[0])


def _file_url(dataset: _Dataset, file_name: str) -> str:
    for resource in dataset.resources:
        if resource.name.lower() == file_name:
            return resource.url
    raise ImportFailedError(f"dataset {dataset.name} has no {file_name}")


async def _lines(client: httpx.AsyncClient, url: str) -> AsyncIterator[bytes]:
    """Yield the lines of a file as it downloads. Only "\\n" ends a line: names may hold other break characters."""
    rest = b""
    async with aclosing(download(client, url, DATA_GOV_RO)) as chunks:
        async for chunk in chunks:
            *lines, rest = (rest + chunk).split(b"\n")
            for line in lines:
                yield line.rstrip(b"\r")
    if rest:
        yield rest.rstrip(b"\r")


async def _records(
    client: httpx.AsyncClient,
    url: str,
    file_name: str,
    columns: tuple[str, ...],
    parse: Callable[..., tuple | None],
) -> AsyncIterator[tuple]:
    """Yield `parse(*values of columns)` for each line, leaving out None. Fields are not quoted."""
    positions: list[int] = []
    width = total = bad = 0
    # Closed here, so that a failure also closes the download.
    async with aclosing(_lines(client, url)) as lines:
        async for line in lines:
            if not positions:
                header = line.decode("utf-8-sig", errors="replace").split("^")
                if missing := [column for column in columns if column not in header]:
                    raise ImportFailedError(f"{file_name} has no column {', '.join(missing)}")
                positions = [header.index(column) for column in columns]
                width = len(header)
                continue
            if not line:
                continue
            total += 1
            if total % _PROGRESS_LINES == 0:
                logger.info("%s: %d lines read", file_name, total)
            try:
                fields = line.decode().split("^")
                # Postgres text cannot hold a NUL character.
                if len(fields) != width or b"\x00" in line:
                    raise ValueError
                record = parse(*(fields[position] for position in positions))
            except ValueError:
                bad += 1
                continue
            if record is not None:
                yield record

    if not positions:
        raise ImportFailedError(f"{file_name} is empty")
    logger.info("%s: %d lines read", file_name, total)
    if bad:
        logger.warning("%s: %d unreadable lines", file_name, bad)
        if bad > total * MAX_BAD_FRACTION:
            raise ImportFailedError(f"{file_name}: {bad} of {total} lines are unreadable")


def _number(text: str, max_digits: int) -> int:
    text = text.strip()
    if len(text) > max_digits:
        raise ValueError
    return int(text)


def _search_text(cui: int, name: str) -> str | None:
    """What the company is found by, or None if its name is unusable or its CUI could not be checked anyway."""
    try:
        parse_cui(str(cui))
    except InvalidCui:
        return None
    key = search_name(name) if len(name) <= _MAX_NAME else ""
    return f" {key} " if key else None


def _county(written: str) -> str:
    """The abbreviation of a county, or "" if it is not one of Romania's."""
    words = " ".join(re.findall(r"[A-Z]+", fold_upper(written)))
    return _COUNTIES.get(words.removeprefix("MUNICIPIUL ").removeprefix("JUDETUL "), "")


def _firm_parser(forms: Counter) -> Callable[[str, str, str, str, str], tuple]:
    def parse(cui: str, reg_no: str, form: str, name: str, county: str) -> tuple:
        form = form.strip().upper()
        forms[form] += 1
        reg_no = reg_no.strip()
        # An F registration code is a natural person's, even where the form column is blank or says otherwise.
        natural_person = form in _NATURAL_PERSON_FORMS or reg_no.upper().startswith("F")
        try:
            number = _number(cui, 18) if cui.strip() else 0
        except ValueError:
            if not natural_person:
                raise
            number = 0
        if natural_person or number <= 0:
            # Only to see whether a company has the same registration number.
            return number, reg_no, None, None, None, False
        name = name.strip()
        return number, reg_no, name, _search_text(number, name), _county(county), True

    return parse


def _status(reg_no: str, code: str) -> tuple:
    if not reg_no.strip():
        raise ValueError
    return reg_no.strip(), _number(code, 9)


def _status_name(code: str, name: str) -> tuple:
    if not name.strip():
        raise ValueError
    return _number(code, 9), name.strip()


def _representative(reg_no: str, name: str, role: str) -> tuple | None:
    if not reg_no.strip():
        raise ValueError
    # Without a name there is nobody to show. An F code is a natural person's.
    if not name.strip() or reg_no.strip().upper().startswith("F"):
        return None
    return reg_no.strip(), name.strip(), role.strip()


def _activity(code: str, name: str, edition: str) -> tuple | None:
    """A code of four digits and its name, not the levels above them."""
    code, name = code.strip(), name.strip()
    if not re.fullmatch(r"\d{4}", code) or not name or edition.strip() not in _CAEN_EDITIONS:
        return None
    return int(code), name


async def fetch_activity_names(client: httpx.AsyncClient) -> dict[int, str]:
    """The name of each CAEN code, from the newest list of ONRC. A code with two names is left out."""
    today = datetime.now(ZoneInfo("Europe/Bucharest")).date()
    _, codes = await _find_dataset(client, _CODES_QUERY, _CODES_TITLE, today)
    url = _file_url(codes, _ACTIVITIES_FILE)
    names: dict[int, set[str]] = {}
    columns = ("CLASA", "DENUMIRE", "VERSIUNE_CAEN")
    async with aclosing(_records(client, url, _ACTIVITIES_FILE, columns, _activity)) as records:
        async for code, name in records:
            names.setdefault(code, set()).add(name)
    found = {code: written.pop() for code, written in names.items() if len(written) == 1}
    if not found:
        raise ImportFailedError(f"{_ACTIVITIES_FILE} has no names")
    return found


async def _counts(connection: asyncpg.Connection, name_table: str = "onrc_name") -> dict[str, int]:
    """How much there is of what must not shrink suddenly."""
    row = await connection.fetchrow(
        f"""
        SELECT count(DISTINCT cui) AS companies, count(status_code) AS statuses,
            (SELECT count(*) FROM {name_table}) AS "company names",
            (SELECT count(*) FROM onrc_representative) AS representatives
        FROM onrc_company
        """
    )
    return dict(row)


# Whether a registration, or a company, is struck off, from all its rows in onrc_company. One that moved to another
# county has both codes, as in rules.py. With a shared number it is not known: that one may be operating.
STRUCK_OFF = f"""coalesce(
    bool_or(status_code = {DEREGISTERED}) AND NOT bool_or(status_code = {OPERATING})
    AND NOT coalesce(bool_or(shared), false),
    false
)"""

_REPLACE = f"""
ANALYZE onrc_stage_firm;
ANALYZE onrc_stage_status;
ANALYZE onrc_stage_representative;
-- The files link everything to a registration number. Where one stands for several companies, nobody can tell whose
-- the statuses and the representatives are.
CREATE TEMPORARY TABLE onrc_stage_shared ON COMMIT DROP AS
    SELECT reg_no FROM onrc_stage_firm GROUP BY reg_no HAVING min(cui) <> max(cui);
ANALYZE onrc_stage_shared;
DELETE FROM onrc_company;
INSERT INTO onrc_company (cui, reg_no, status_code, shared, county)
    SELECT DISTINCT f.cui, f.reg_no, s.code, d.reg_no IS NOT NULL, f.county
    FROM onrc_stage_firm f LEFT JOIN onrc_stage_shared d USING (reg_no)
    LEFT JOIN onrc_stage_status s ON s.reg_no = f.reg_no AND d.reg_no IS NULL
    WHERE f.kept;
DELETE FROM onrc_status_name;
INSERT INTO onrc_status_name (code, name) SELECT DISTINCT ON (code) code, name FROM onrc_stage_name;
ANALYZE onrc_company;
CREATE TABLE onrc_name_new (LIKE onrc_name);
-- In the order of the index, so that names found together are stored together.
INSERT INTO onrc_name_new (cui, name, search, struck_off)
    SELECT DISTINCT f.cui, f.name, f.search COLLATE "C" AS search, c.struck_off
    FROM onrc_stage_firm f JOIN (SELECT cui, {STRUCK_OFF} AS struck_off FROM onrc_company GROUP BY cui) c USING (cui)
    WHERE f.search IS NOT NULL ORDER BY struck_off, search;
-- A company that moved keeps its old registration, struck off, whose representatives may be former ones. They count
-- only if the company has no other registration.
DELETE FROM onrc_representative;
INSERT INTO onrc_representative (cui, name, role)
    SELECT DISTINCT r.cui, p.name, p.role
    FROM (
        SELECT cui, reg_no, {STRUCK_OFF} AS struck_off,
            bool_and({STRUCK_OFF}) OVER (PARTITION BY cui) AS all_struck_off, bool_or(shared) AS shared
        FROM onrc_company GROUP BY cui, reg_no
    ) r JOIN onrc_stage_representative p USING (reg_no)
    WHERE NOT r.shared AND (r.all_struck_off OR NOT r.struck_off);
ANALYZE onrc_representative;
"""


async def _swap_names(connection: asyncpg.Connection) -> None:
    """Put the new names, with their indexes, in the place of the old ones.

    Adding millions of names to the index in use would take far longer than building a new one. Readers wait only from
    here to the commit, so this comes last.
    """
    # More memory makes it much faster. Parallel workers would need more shared memory than a container has.
    await connection.execute("SET LOCAL maintenance_work_mem = '256MB'; SET LOCAL max_parallel_maintenance_workers = 0")
    for name, definition in NAME_INDEXES.items():
        await connection.execute(f"CREATE INDEX {name}_new ON onrc_name_new USING {definition}")
    await connection.execute(
        "ANALYZE onrc_name_new; DROP TABLE onrc_name; ALTER TABLE onrc_name_new RENAME TO onrc_name"
    )
    for name in NAME_INDEXES:
        await connection.execute(f"ALTER INDEX {name}_new RENAME TO {name}")


async def _load(
    connection: asyncpg.Connection,
    client: httpx.AsyncClient,
    firms_url: str,
    status_url: str,
    names_url: str,
    people_url: str,
) -> None:
    """Replace the registry tables, through staging tables that live only as long as the transaction."""
    await connection.execute(
        """
        CREATE TEMPORARY TABLE onrc_stage_firm (
            cui bigint, reg_no text, name text, search text, county text, kept boolean
        ) ON COMMIT DROP;
        CREATE TEMPORARY TABLE onrc_stage_status (reg_no text, code integer) ON COMMIT DROP;
        CREATE TEMPORARY TABLE onrc_stage_name (code integer, name text) ON COMMIT DROP;
        CREATE TEMPORARY TABLE onrc_stage_representative (reg_no text, name text, role text) ON COMMIT DROP;
        """
    )
    forms: Counter = Counter()
    # The small files first, so that a problem with them shows before the large download.
    for table, url, file_name, columns, parse in (
        ("onrc_stage_name", names_url, _NAMES_FILE, ("COD", "DENUMIRE"), _status_name),
        ("onrc_stage_status", status_url, _STATUS_FILE, ("COD_INMATRICULARE", "COD"), _status),
        (
            "onrc_stage_representative",
            people_url,
            _PEOPLE_FILE,
            ("COD_INMATRICULARE", "PERSOANA_IMPUTERNICITA", "CALITATE"),
            _representative,
        ),
        (
            "onrc_stage_firm",
            firms_url,
            _FIRMS_FILE,
            ("CUI", "COD_INMATRICULARE", "FORMA_JURIDICA", "DENUMIRE", "ADR_JUDET"),
            _firm_parser(forms),
        ),
    ):
        logger.info("loading %s", file_name)
        await connection.copy_records_to_table(table, records=_records(client, url, file_name, columns, parse))
    logger.info("legal forms: %s", ", ".join(f"{form or '(none)'}={count}" for form, count in forms.most_common()))
    logger.info("natural person forms skipped: %s", ", ".join(sorted(_NATURAL_PERSON_FORMS & forms.keys())) or "none")

    logger.info("replacing the registry tables")
    previous = await _counts(connection)
    # DELETE, not TRUNCATE: readers keep seeing the old rows until the commit.
    await connection.execute(_REPLACE)
    shared = await connection.fetchrow(
        "SELECT count(DISTINCT reg_no), count(DISTINCT cui) FROM onrc_company WHERE shared"
    )
    logger.info("%d registration numbers with more than one CUI, of %d companies: not used", *shared)
    without = await connection.fetchval("SELECT count(DISTINCT cui) FROM onrc_company WHERE county = ''")
    logger.info("%d companies without a county that is known", without)
    new = await _counts(connection, "onrc_name_new")
    names = await connection.fetchval("SELECT count(*) FROM onrc_status_name")
    logger.info("%s, %d status names", ", ".join(f"{count} {what}" for what, count in new.items()), names)
    for what, count in new.items():
        if not count or count < previous[what] * MIN_FRACTION_OF_PREVIOUS:
            raise ImportFailedError(f"the new data is too small: {count} {what}, previously {previous[what]}")
    if not names:
        raise ImportFailedError("the new data is too small: no status names")
    logger.info("building the name search")
    await _swap_names(connection)


async def import_latest(
    pool: asyncpg.Pool, client: httpx.AsyncClient, force: bool = False, today: date | None = None
) -> date:
    """Import the newest files, unless their date is already imported. Return the date of the data now stored.

    An import by an earlier version of the code, which kept less, is made again.

    All of it is one transaction: a failed or cancelled import leaves the old data and no staging tables.
    """
    today = today or datetime.now(ZoneInfo("Europe/Bucharest")).date()
    async with pool.acquire() as connection, connection.transaction():
        if not await connection.fetchval("SELECT pg_try_advisory_xact_lock($1)", REGISTRY_LOCK):
            raise ImportRunningError("another registry import is running")

        file_date, firms = await _find_dataset(client, _FIRMS_QUERY, _FIRMS_TITLE, today)
        imported = await connection.fetchval("SELECT file_date FROM onrc_import")
        # An import from an earlier version of the code lacks some of this.
        complete = await connection.fetchval(
            """
            SELECT EXISTS (SELECT FROM onrc_name) AND EXISTS (SELECT FROM onrc_representative)
                AND EXISTS (SELECT FROM onrc_company WHERE shared IS NOT NULL)
                AND EXISTS (SELECT FROM onrc_company WHERE county IS NOT NULL)
            """
        )
        if imported and not force and imported > file_date and not complete:
            logger.warning(
                "the stored registry files of %s lack data that this version needs, but those offered now are older, "
                "of %s: import them with --force, or wait for newer ones",
                imported,
                file_date,
            )
            return imported
        if imported and not force and imported >= file_date and complete:
            logger.info("the registry files of %s are already imported", imported)
            return imported
        codes_date, codes = await _find_dataset(client, _CODES_QUERY, _CODES_TITLE, today)
        logger.info("importing the registry files of %s, with the status codes of %s", file_date, codes_date)

        await _load(
            connection,
            client,
            _file_url(firms, _FIRMS_FILE),
            _file_url(firms, _STATUS_FILE),
            _file_url(codes, _NAMES_FILE),
            _file_url(firms, _PEOPLE_FILE),
        )
        await connection.execute("DELETE FROM onrc_import")
        await connection.execute("INSERT INTO onrc_import VALUES ($1, $2, now())", file_date, DATASET_URL + firms.name)
        # What a stored report says of a shared number may come from an import that did not know this, and one that
        # says that the file must be imported is no longer right. This comes last, to leave as little time as possible:
        # a report saved from here to the commit can still hold the old data, until it is no longer fresh.
        await connection.execute(
            """
            DELETE FROM report_cache WHERE cui IN (SELECT cui FROM onrc_company WHERE shared);
            DELETE FROM report_cache WHERE report @> '{"results": [{"representatives": {"status": "not_imported"}}]}';
            """
        )
    logger.info("imported the registry files of %s", file_date)
    return file_date


# One statement, so that an import finishing meanwhile cannot mix old and new rows.
_STATUS_QUERY = """
SELECT DISTINCT i.file_date, i.dataset_url, i.imported_at, c.cui, c.status_code, n.name,
    EXISTS (SELECT FROM onrc_company WHERE cui = $1 AND shared) AS some_shared,
    EXISTS (SELECT FROM onrc_company WHERE cui = $1 AND shared IS NOT TRUE) AS some_own
FROM onrc_import i
LEFT JOIN onrc_company c ON c.cui = $1
LEFT JOIN onrc_status_name n ON n.code = c.status_code
ORDER BY c.status_code
"""


async def fetch_status(pool: asyncpg.Pool, cui: int) -> SourceResult:
    """Return the company's status codes as of the date of the imported files.

    A registration number that stands for several companies tells nothing about this one. The result is then partial,
    or failed if the company has no other number.
    """
    try:
        async with pool.acquire(timeout=10) as connection:
            rows = await connection.fetch(_STATUS_QUERY, cui, timeout=10)
        if not rows:
            raise LookupError("nothing has been imported")
    except Exception as error:
        log_failure(logger, _SOURCE, error)
        return SourceResult(source=_SOURCE, status="failed", facts=[])

    checked = {"url": rows[0]["dataset_url"], "retrieved_at": rows[0]["imported_at"], "as_of": rows[0]["file_date"]}
    if rows[0]["cui"] is None:
        return SourceResult(source=_SOURCE, status="not_found", facts=[], **checked)
    if not rows[0]["some_own"]:
        return SourceResult(source=_SOURCE, status="failed", facts=[], **checked)
    facts: list[Fact] = []
    for index, row in enumerate((row for row in rows if row["status_code"] is not None), start=1):
        for key, value in (("status_code", row["status_code"]), ("status", row["name"] or _UNKNOWN_STATUS)):
            facts.append(
                Fact(
                    id=f"{_SOURCE}.{key}.{index}",
                    key=key,
                    value=value,
                    source=_SOURCE,
                    source_url=row["dataset_url"],
                    retrieved_at=row["imported_at"],
                    as_of=row["file_date"],
                )
            )
    return SourceResult(source=_SOURCE, status="ok", facts=facts, partial=rows[0]["some_shared"], **checked)


def _rank(role: str) -> int:
    """The place of a role in the list: administrators first, before those a court named or who act for a while.

    Supervisory boards come last: they can be large, and do not run the company.
    """
    if role == "administrator" or role.startswith("administrator si "):
        return 0
    if role.startswith("administrator"):
        return 1
    return 3 if "supraveghere" in role else 2


async def fetch_representatives(pool: asyncpg.Pool, cui: int) -> Representatives | None:
    """The company's legal representatives as of the date of the imported files. None: they were never imported."""
    async with pool.acquire(timeout=10) as connection:
        rows = await connection.fetch(
            """
            SELECT i.file_date, r.name, r.role,
                EXISTS (SELECT FROM onrc_company WHERE cui = $1 AND shared) AS some_shared,
                EXISTS (SELECT FROM onrc_company WHERE cui = $1 AND shared IS NOT TRUE) AS some_own
            FROM onrc_import i LEFT JOIN onrc_representative r ON r.cui = $1
            WHERE EXISTS (SELECT FROM onrc_representative) ORDER BY r.role, r.name
            """,
            cui,
            timeout=10,
        )
    if not rows:
        return None
    people = [Representative(row["name"], row["role"]) for row in rows if row["name"] is not None]
    # They are sorted by role and name already.
    people.sort(key=lambda person: _rank(person.role))
    status = "unavailable" if not rows[0]["some_own"] else "partial" if rows[0]["some_shared"] else "ok"
    return Representatives(
        status=status,
        file_date=rows[0]["file_date"],
        people=people[:_NAMED_PEOPLE],
        more=len(people[_NAMED_PEOPLE:]),
    )
