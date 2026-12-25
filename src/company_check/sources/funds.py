"""EU-funded projects: the lists of the programmes of 2014-2020, imported from data.gov.ro.

There is one spreadsheet for each programme and date, and no CUI in most, so projects are matched by the name of the
beneficiary and its legal form. Beneficiaries can be people. Their names are never logged, and only projects whose
beneficiary has the name of a legal entity in the imported registry are stored: that import leaves out sole traders and
family businesses. Those that the lists call so are left out here, because a company can have the same name.
"""

import asyncio
import io
import logging
import re
import unicodedata
from collections.abc import Iterator
from contextlib import aclosing
from datetime import date, datetime
from itertools import islice
from typing import NamedTuple

import asyncpg
import httpx
from python_calamine import CalamineWorkbook

from company_check.models import Project, Projects, SourceResult
from company_check.names import legal_form, normalize_name, search_name, without_status
from company_check.sources.common import (
    DATA_GOV_RO,
    DATASET_URL,
    ImportFailedError,
    ImportRunningError,
    Resource,
    cell_text,
    check_unpacked_size,
    download,
    fetch_resources,
    log_failure,
    may_be_temporary,
    whole_lei,
)
from company_check.texts import fold

_SOURCE = "eu_funds"
_DATASET = "proiecte-contractate"
# Anyone who publishes on data.gov.ro can choose a name, so only this publisher's dataset counts.
_PUBLISHER_ID = "628181ce-cb3a-491a-babc-6bd75ed8b2d8"
PROGRAMMES = ("POIM", "POR", "POCU", "POC", "POCA", "POAT", "POAD")
_PROGRAMME = re.compile(rf"\b({'|'.join(PROGRAMMES)})\b")
_MONTHS = (
    *("ianuarie", "februarie", "martie", "aprilie", "mai", "iunie"),
    *("iulie", "august", "septembrie", "octombrie", "noiembrie", "decembrie"),
)
_NAMED_DATE = re.compile(rf"(\d{{1,2}}) ({'|'.join(_MONTHS)}) (\d{{4}})")
_NUMERIC_DATE = re.compile(r"(\d{1,2})[./,-](\d{1,2})[./,-](\d{4})")

# The largest file had 6 MB, and 42 MB unpacked. Far more could use up the memory of the bot.
MAX_FILE_BYTES = 50 * 10**6
MAX_UNPACKED_BYTES = 500 * 10**6
MAX_MEMBERS = 100

# What the header of each needed column starts with, in lowercase and without diacritics. The words after it vary.
_COLUMNS = {
    "beneficiary": ("denumire beneficiar", "nume beneficiar"),
    "title": ("titlu proiect",),
    "stage": ("stadiu proiect",),
}
# Not every list has these. The eligible value is only a part of the total one, and is not used in its place.
_OPTIONAL_COLUMNS = {
    "code": ("cod smis", "codsmis", "cod mysmis", "cod my smis"),
    "started": ("data de incepere",),
    "value": ("total valoare proiect",),
}
# The header is among the first rows, below a few with titles.
_HEADER_ROWS = 20
# Below the header, its translation.
_TRANSLATED_TITLE = "project title"
# One programme writes the beneficiary, its CUI and the partners in one cell.
_LEADER = re.compile(r"\s*L\s*:\s*(.+?)(?:\s*\bCUI\b\s*\d*)?\s*(?:;\s*PARTENERI\b.*)?", re.IGNORECASE | re.DOTALL)

# A legal form that a place or a remark can follow, at the end of the part of a name before those. "sa" and "să" are
# also words and "s.a." means "and others", so the short forms count only in capitals. SCS and SCA are left out: they
# cannot be told from "S.C." and an initial. Nor is a form what follows an initial with a dot, as in "C.A.S.A.", or a
# hyphen in a word, as in "MA-RA".
_FORM_WRITTEN = re.compile(
    r"(?<![^\W_])(?<!\b[^\W_]\.)(?<![^\W_][-\u2010\u2011])"
    r"(?:(?i:S\W{0,2}R\W{0,2}L|LIMITAT\w|AC[TȚŢ]IUNI)|S\W{0,2}A|S\W{0,2}N\W{0,2}C|R\W{0,2}A)$"
)
# More initials after it, as in "S.A.R.L.".
_MORE_INITIALS = re.compile(r"\.[^\W\d_]\b")
# The short forms can also start a word with a hyphen. SRL cannot, and has "-D" after it.
_SHORT_FORMS = ("SA", "SNC", "RA")
_JOINED = re.compile(r"[-\u2010\u2011][^\W_]")

# How the lists write sole traders, family businesses and the practices of doctors, lawyers and notaries. For a
# normalised name.
_SOLE_TRADER = re.compile(
    r"\b(P ?F ?A|P ?F|I ?I|I ?F|A ?F|C ?M ?I|PERSOAN[AE] FIZIC[AE]|INTREPRINDERE\w* (INDIVIDUAL|FAMILIAL)\w*"
    r"|ASOCIATI\w* FAMILIAL\w*|CABINET\w*|BIROU\w* (DE )?(INDIVIDUAL|NOTAR|AVOCAT|EXECUTOR)\w*)\b"
)

# An import fails above this share of unreadable rows in a file,
MAX_BAD_FRACTION = 0.01
# or if it has fewer projects than this share of the previous import.
MIN_FRACTION_OF_PREVIOUS = 0.8

# The most characters of a beneficiary. The longest had 3,622. Reading a far longer one would take very long.
MAX_BENEFICIARY = 5_000

# How many projects are kept in a report, and the most of the title of one.
_NEWEST = 10
_TITLE_LIMIT = 300

# Any fixed number other than those of the other imports and the tables.
_IMPORT_LOCK = 7_301_004

logger = logging.getLogger(__name__)


class RegistryMissingError(ImportFailedError):
    """The names of companies, which tell what may be stored, have not been imported yet."""


def _programme(name: str) -> str | None:
    """The programme whose list of projects a file is. None: it is something else, or cannot be told."""
    plain = re.sub(r"[\W_]+", " ", fold(name))
    found = set(_PROGRAMME.findall(plain.upper()))
    return found.pop() if len(found) == 1 and "proiect" in plain else None


def _day(year: str, month: int, day: str) -> date | None:
    try:
        return date(int(year), month, int(day))
    except ValueError:
        return None


def _file_date(name: str, created: str) -> date:
    """The date that the publisher gives a file: the one in its name, but some were uploaded before that."""
    uploaded = date.fromisoformat(created[:10])
    named = None
    if match := _NAMED_DATE.search(fold(name)):
        named = _day(match[3], _MONTHS.index(match[2]) + 1, match[1])
    elif match := _NUMERIC_DATE.search(name):
        named = _day(match[3], int(match[2]), match[1])
    return min(named or uploaded, uploaded)


async def _find_files(client: httpx.AsyncClient) -> dict[str, Resource]:
    """The file of each programme that was uploaded last."""
    found: dict[str, Resource] = {}
    others = []
    for resource in await fetch_resources(client, _DATASET, _PUBLISHER_ID):
        programme = _programme(resource.name)
        if programme is None:
            others.append(resource.created)
        elif programme not in found or resource.created > found[programme].created:
            found[programme] = resource
    logger.info("%d files are not lists of projects of a known programme", len(others))
    if not found:
        raise ImportFailedError("no list of EU-funded projects found")
    newest = max(resource.created for resource in found.values())
    if newer := sum(created > newest for created in others):
        logger.warning("%d files newer than the lists used have a name that is not recognised", newer)
    return {programme: found[programme] for programme in PROGRAMMES if programme in found}


def _started(value: object) -> date | None:
    """The day a project starts. None: the file does not give it, or not as a date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    match = _NUMERIC_DATE.fullmatch(str(value).strip())
    return _day(match[3], int(match[2]), match[1]) if match else None


def _value(value: object) -> int | None:
    """The total value of a project. None: the file does not give one that can be read. No project costs nothing."""
    try:
        return whole_lei(value) or None
    except ValueError:
        return None


def _stage(value: object) -> str:
    """How far a project is. The programmes write it in many ways."""
    text = fold(str(value))
    if "rezili" in text or "revocat" in text:
        return "terminating" if re.search(r"\b(curs|proces) de\b", text) else "terminated"
    # Continued with the money of the next programme, also where its first part is finished.
    if "etapiz" in text:
        return "phased"
    if "nefinalizat" in text:
        return "unfinished"
    if "finalizat" in text:
        return "finished"
    if "nefunctional" in text:
        return "nonfunctional"
    return "running" if re.search(r"\bimplementare\b", text) else "unknown"


def _positions(row: list) -> dict[str, int] | None:
    """Where the columns are, if this is the header."""
    cells = [" ".join(fold(str(cell)).split()) for cell in row]
    found = {}
    for column, starts in (_COLUMNS | _OPTIONAL_COLUMNS).items():
        position = next((index for index, cell in enumerate(cells) if cell.startswith(starts)), None)
        if position is not None:
            found[column] = position
    return found if _COLUMNS.keys() <= found.keys() else None


def _project_rows(content: bytes) -> Iterator[dict[str, object]]:
    """The needed cells of each row below the header, from every sheet that has one."""
    workbook = CalamineWorkbook.from_filelike(io.BytesIO(content))
    for name in workbook.sheet_names:
        rows = workbook.get_sheet_by_name(name).iter_rows()
        positions = next(filter(None, map(_positions, islice(rows, _HEADER_ROWS))), None)
        if positions is None:
            continue
        for row in rows:
            yield {column: row[position] for column, position in positions.items()}


def _is_project(cells: dict[str, object]) -> bool:
    """Whether a row starts a project. Others have sums, the numbers of the columns, or more about the one above."""
    beneficiary, title = cells["beneficiary"], cells["title"]
    if isinstance(title, str) and fold(title).strip() == _TRANSLATED_TITLE:
        return False
    named = isinstance(beneficiary, str) and any(char.isalpha() for char in beneficiary)
    return named or (isinstance(title, str) and any(char.isalpha() for char in title))


def _form(name: str) -> str:
    """The legal form in a name, or "" if it has none. An SRL-D is an SRL, and drops the D after a few years."""
    form = legal_form(name) or ""
    return "SRL" if form == "SRL D" else form


def _cut(name: str) -> tuple[str, str] | None:
    """The name for searching and the legal form of a name that goes on after its form, such as with a place."""
    name = unicodedata.normalize("NFC", name)
    for word in re.finditer(r"[^\W_]+", name):
        start = name[: word.end()]
        if (
            _FORM_WRITTEN.search(start)
            and not _MORE_INITIALS.match(name, word.end())
            and (form := _form(start))
            and not (form in _SHORT_FORMS and _JOINED.match(name, word.end()))
            and (key := search_name(start))
        ):
            return f" {key} ", form
    return None


def _is_sole_trader(name: str) -> bool:
    """Whether a beneficiary is one person or family by its form, and not a company with such words in its name."""
    return not _form(name) and not _cut(name) and bool(_SOLE_TRADER.search(normalize_name(name)))


class _Listed(NamedTuple):
    """A project of one beneficiary: a row for the table, and below that what is needed only until it is stored."""

    # With a space before and after, as in the names of the registry.
    search: str
    form: str
    programme: str
    title: str
    value: int | None
    stage: str
    started: date | None
    # What tells the projects of a programme apart.
    code: str
    # The name and the form without what comes after the form, if there is one.
    cut: tuple[str, str] | None


_TABLE_COLUMNS = 7


def _add(projects: dict[tuple, _Listed], project: _Listed) -> None:
    """Add a project. It can have several rows: one that ended early must not look as if it had not."""
    key = (project.programme, project.search, project.form, project.code)
    if first := projects.get(key):
        stages = (project.stage, first.stage)
        project = first._replace(
            value=max(filter(None, (project.value, first.value)), default=None),
            stage=next((ended for ended in ("terminated", "terminating") if ended in stages), first.stage),
        )
    projects[key] = project


def _read(content: bytes, programme: str) -> list[_Listed]:
    """The projects in a file, each once for each beneficiary. It takes seconds, so it must not run in the event loop.

    The names may be of people: they are not to be stored before they are checked.
    """
    projects: dict[tuple, _Listed] = {}
    total = bad = sole_traders = 0
    try:
        check_unpacked_size(content, programme, MAX_UNPACKED_BYTES, MAX_MEMBERS)
        for cells in _project_rows(content):
            if not _is_project(cells):
                continue
            total += 1
            try:
                beneficiary = cell_text(cells["beneficiary"])
                title = " ".join(cell_text(cells["title"]).split())
                code = cell_text(cells.get("code", ""))
                if len(beneficiary) > MAX_BENEFICIARY:
                    raise ValueError
            except ValueError:
                bad += 1
                continue
            if leader := _LEADER.fullmatch(beneficiary):
                beneficiary = leader[1]
            if _is_sole_trader(beneficiary):
                sole_traders += 1
                continue
            if not (key := search_name(beneficiary)):
                bad += 1
                continue
            project = _Listed(
                search=f" {key} ",
                form=_form(beneficiary),
                programme=programme,
                title=title,
                value=_value(cells.get("value", "")),
                stage=_stage(cells["stage"]),
                started=_started(cells.get("started", "")),
                code=code or f"title {fold(title)}",
                cut=_cut(beneficiary),
            )
            _add(projects, project)
    except ImportFailedError:
        raise
    # A fault inside the library is not an Exception, and would stop the bot.
    except BaseException as error:
        raise ImportFailedError(f"{programme}: the file cannot be read ({type(error).__name__})") from None
    if not projects and not sole_traders:
        raise ImportFailedError(f"{programme}: the file has no projects that can be read")
    if bad > total * MAX_BAD_FRACTION:
        raise ImportFailedError(f"{programme}: {bad} of {total} rows are unreadable")
    found = list(projects.values())
    logger.info(
        "%s: %d projects read, %d with a value, %d terminated; left out: %d of sole traders, %d unreadable rows",
        programme,
        len(found),
        sum(project.value is not None for project in found),
        sum(project.stage == "terminated" for project in found),
        sole_traders,
        bad,
    )
    return found


async def _load(client: httpx.AsyncClient, programme: str, url: str) -> list[_Listed] | None:
    """The projects of one programme, or None if its file is not there or cannot be read."""
    logger.info("loading the projects of %s", programme)
    try:
        async with aclosing(download(client, url, DATA_GOV_RO, MAX_FILE_BYTES)) as chunks:
            content = b"".join([chunk async for chunk in chunks])
        return await asyncio.to_thread(_read, content, programme)
    except ImportFailedError as error:
        logger.warning("%s", error)
    except httpx.HTTPStatusError as error:
        if may_be_temporary(error):
            raise
        logger.warning("%s: the file cannot be downloaded: status %d", programme, error.response.status_code)
    return None


# One look into the index for each name takes far less than a second for all. `search = ANY(...)` took a minute.
# Both values of `struck_off`, here and below, are what lets the index be used.
_KNOWN_QUERY = """
SELECT given.search FROM unnest($1::text[]) AS given (search)
WHERE EXISTS (SELECT FROM onrc_name n WHERE n.struck_off IN (false, true) AND n.search = given.search)
"""


def _of_companies(projects: list[_Listed], known: set[str]) -> list[_Listed]:
    """The projects whose beneficiary has one of the known names, if need be without what comes after its form."""
    kept: dict[tuple, _Listed] = {}
    cut = 0
    for project in projects:
        # The whole name first: that of some companies has a form in the middle.
        if project.search not in known:
            if project.cut is None or project.cut[0] not in known:
                continue
            project = project._replace(search=project.cut[0], form=project.cut[1])
            cut += 1
        _add(kept, project)
    logger.info("%d of %d projects have the name of a company in the registry", len(kept), len(projects))
    logger.info("%d rows have it only without the words after the legal form", cut)
    return list(kept.values())


async def _replace(connection: asyncpg.Connection, projects: list[_Listed]) -> int:
    """Put the projects of legal entities in the place of the old ones. Return how many there are."""
    # The name table is in use from here to the commit, and an import of the registry waits for that. So not earlier.
    given = {project.search for project in projects} | {project.cut[0] for project in projects if project.cut}
    known = {row["search"] for row in await connection.fetch(_KNOWN_QUERY, list(given))}
    kept = [project[:_TABLE_COLUMNS] for project in _of_companies(projects, known)]
    # DELETE, not TRUNCATE: readers keep seeing the old rows until the commit.
    await connection.execute("DELETE FROM eu_project")
    await connection.copy_records_to_table("eu_project", records=kept)
    await connection.execute("ANALYZE eu_project")
    return len(kept)


def _warn_of(read: set[str]) -> None:
    if missing := [programme for programme in PROGRAMMES if programme not in read]:
        logger.warning("no readable list of projects for %s", ", ".join(missing))


async def import_latest(pool: asyncpg.Pool, client: httpx.AsyncClient, force: bool = False) -> date:
    """Import the newest list of each programme, unless the same files are already imported. Return the newest date.

    All of it is one transaction: a failed or cancelled import leaves the old data. A programme whose list cannot be
    read is recorded as such, but only if there is no older data of it.
    """
    async with pool.acquire() as connection:
        # Before the transaction, which would keep the name table in use during the downloads.
        registry_date = await connection.fetchval(
            "SELECT file_date FROM onrc_import WHERE EXISTS (SELECT FROM onrc_name)"
        )
        if registry_date is None:
            raise RegistryMissingError(
                "the EU-funded projects were not imported: the trade registry must be imported first, with "
                "company-check import-onrc"
            )
        async with connection.transaction():
            return await _import(connection, client, force, registry_date)


async def _import(connection: asyncpg.Connection, client: httpx.AsyncClient, force: bool, registry_date: date) -> date:
    if not await connection.fetchval("SELECT pg_try_advisory_xact_lock($1)", _IMPORT_LOCK):
        raise ImportRunningError("another import of EU-funded projects is running")

    files = await _find_files(client)
    resources = {programme: f"{resource.id} {resource.modified}" for programme, resource in files.items()}
    imported = await connection.fetch("SELECT programme, file_date, resource, registry_date FROM eu_project_import")
    before = {row["programme"]: row["file_date"] for row in imported if row["file_date"]}
    same_files = {row["programme"]: row["resource"] for row in imported} == resources
    # Newer names can be those of beneficiaries that were left out before.
    if imported and not force and same_files and all(row["registry_date"] == registry_date for row in imported):
        _warn_of(before.keys())
        logger.info("the lists of EU-funded projects are already imported")
        return max(before.values())

    projects: list[_Listed] = []
    dates: dict[str, date] = {}
    for programme, resource in files.items():
        if (found := await _load(client, programme, resource.url)) is not None:
            projects += found
            dates[programme] = _file_date(resource.name, resource.created)
    _warn_of(dates.keys())
    if not dates:
        raise ImportFailedError("none of the lists of EU-funded projects can be read")
    if not force and (lost := [programme for programme in before if programme not in dates]):
        raise ImportFailedError(
            f"the lists of {', '.join(lost)}, imported before, cannot be read now: to go on without them, use --force"
        )

    logger.info("replacing the EU-funded projects")
    # Without the lists that are lost: that was decided above.
    previous = await connection.fetchval("SELECT count(*) FROM eu_project WHERE programme = ANY($1)", list(dates))
    count = await _replace(connection, projects)
    if not count:
        raise ImportFailedError("no beneficiary of the EU-funded projects is in the trade registry")
    if count < previous * MIN_FRACTION_OF_PREVIOUS:
        raise ImportFailedError(f"the new data is too small: {count} projects, previously {previous}")
    await connection.execute("DELETE FROM eu_project_import")
    await connection.executemany(
        "INSERT INTO eu_project_import VALUES ($1, $2, $3, $4, now(), $5)",
        [
            (programme, dates.get(programme), resource, DATASET_URL + _DATASET, registry_date)
            for programme, resource in resources.items()
        ],
    )
    # Until the first import, reports say that the projects could not be checked. This comes last, to leave as little
    # time as possible: a report saved from here to the commit says so until it is no longer fresh.
    if not imported:
        await connection.execute(
            """
            DELETE FROM report_cache WHERE report @> '{"results": [{"source": "eu_funds", "status": "failed"}]}'
            """
        )
    logger.info("imported %d EU-funded projects of %d programmes", count, len(dates))
    return max(dates.values())


_OWNERS_QUERY = "SELECT cui, name FROM onrc_name WHERE struck_off IN (false, true) AND search = $1"
# A start in the future is most likely a typing error, so it comes after the others, and those without one come last.
_NEWEST_QUERY = """
SELECT left(title, $2) AS title, programme, value, stage, started FROM eu_project
WHERE search = $1 AND form = ANY($4)
ORDER BY started > current_date, started DESC, title, programme, value LIMIT $3
"""


def _own_forms(cui: int, name: str, names: list[tuple[int, str]]) -> list[str]:
    """The legal forms with which a project under this name is certainly the company's, "" for one without a form.

    `names` are those in the registry that differ from this one at most in the form, with the CUI of each.
    """
    if all(owner != cui for owner, _ in names):
        return []
    others = {_form(other) for owner, other in names if owner != cui}
    own = {_form(name)} - {""} or {_form(written) for owner, written in names if owner == cui}
    if not others:
        return ["", *(own - {""})] if len(own) == 1 else [""]
    # Another company whose form is not known can have any.
    return [] if "" in others or len(own) > 1 else list(own - {""} - others)


async def fetch_projects(pool: asyncpg.Pool, cui: int, name: str) -> SourceResult:
    """Return how many projects the lists have under exactly this name and legal form, and the newest.

    Those that can be another company's are only counted: the name is also that of another, or the form differs."""
    try:
        async with pool.acquire(timeout=10) as connection:
            # ANAF can give the state of the company with its name, such as "- in insolventa". If the registry has the
            # company under the whole name, the words are part of it: without them it can be another company's.
            for written in dict.fromkeys((name, without_status(name))):
                search = f" {search_name(written)} "
                # Not in the transaction below: in it, names that a finishing import has just put there would be
                # invisible.
                rows = await connection.fetch(_OWNERS_QUERY, search, timeout=10)
                names = [(row["cui"], row["name"]) for row in rows]
                if any(owner == cui for owner, _ in names):
                    break
            name = written
            forms = _own_forms(cui, name, names)
            # These queries see the same data, also if an import finishes meanwhile.
            async with connection.transaction(isolation="repeatable_read", readonly=True):
                files = await connection.fetch("SELECT * FROM eu_project_import", timeout=10)
                counts = await connection.fetch(
                    "SELECT form, count(*) FROM eu_project WHERE search = $1 GROUP BY form", search, timeout=10
                )
                newest = await connection.fetch(_NEWEST_QUERY, search, _TITLE_LIMIT, _NEWEST, forms, timeout=10)
        if not files:
            raise LookupError("nothing has been imported")
    except Exception as error:
        log_failure(logger, _SOURCE, error)
        return SourceResult(source=_SOURCE, status="failed", facts=[])

    dates = {row["programme"]: row["file_date"] for row in files if row["file_date"]}
    total = sum(row["count"] for row in counts if row["form"] in forms)
    unclear = sum(row["count"] for row in counts) - total
    # Of a name that is not in the registry no projects are kept, such as those of public institutions.
    unlisted = not unclear and all(owner != cui for owner, _ in names)
    projects = Projects(
        total=total,
        newest=[Project(**row) for row in newest],
        programmes={programme: dates[programme] for programme in PROGRAMMES if programme in dates},
        missing=[programme for programme in PROGRAMMES if programme not in dates],
        unclear=unclear,
        unlisted=unlisted,
    )
    return SourceResult(
        source=_SOURCE,
        status="ok" if total else "not_found",
        facts=[],
        partial=bool(unclear or unlisted or projects.missing),
        url=files[0]["dataset_url"],
        retrieved_at=files[0]["imported_at"],
        projects=projects,
    )
