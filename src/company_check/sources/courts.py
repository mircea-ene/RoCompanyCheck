"""Court cases from portal.just.ro, which can be searched only by the name of a party."""

import asyncio
import calendar
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import httpx
from defusedxml import ElementTree

from company_check.models import CaseKey, Fact, SourceResult
from company_check.sources.common import log_failure, request

# Plain HTTP, because the service does not work over HTTPS (it answers 525).
SEARCH_URL = "http://portalquery.just.ro/query.asmx"
# There is no direct link to a case, so facts point to the public portal.
PORTAL_URL = "http://portal.just.ro"
_SOURCE = "courts"
_NAMESPACE = "portalquery.just.ro"
# The undated search gives all years at once. For large companies the service may not answer it in time, or it
# gives only a part, mostly the oldest cases. Then shorter periods are searched one by one.
_TIMEOUT_SECONDS = 40
_WINDOW_TIMEOUT_SECONDS = 15
_WINDOWS_AT_ONCE = 3
# The timeouts above are for a silent service. These are for all the undated search takes, and for all of it.
_UNDATED_SECONDS = 60
_TOTAL_SECONDS = 95
_YEARS = 3
# No case is expected from before.
_HISTORY_START = date(1990, 1, 1)
# The most cases the service returns for one search.
_CAP = 1000
# How many of the cases become facts. The others only have a key.
LISTED_CASES = 20

_NAME_FORM = re.compile(r" (SRL D|SRL|SA|SNC|SCS|SCA|RA)$")
# What courts write after a party's name: its status, or who acts for it. Matched against normalized names.
_PARTY_SUFFIX = re.compile(
    r"((SOCIETATE )?IN (JUDICIAL )?(INSOLVENTA|FALIMENT|REORGANIZARE|LICHIDARE|PROCEDURA)|PRIN)\b"
)
# The company's own status at the end of its name as written, once diacritics are gone.
_OWN_STATUS = re.compile(
    r"[\s,(\-\u2013\u2014]+(SOCIETATE\s+)?IN\s+(JUDICIAL\s+)?(INSOLVENTA|INSOLVENCY|FALIMENT|REORGANIZARE|LICHIDARE|PROCEDURA)"
    r"(\s+(DE|INSOLVENTA|REORGANIZARE|FALIMENT|JUDICIARA|SIMPLIFICATA|GENERALA))*[\s).]*$",
    re.IGNORECASE,
)
_QUOTES = re.compile("''|[\"\u201c\u201d\u201e\u00ab\u00bb]")
# Matched against names as written, to build the search term.
_WRITTEN_PREFIX = re.compile(r"^\W*S\.?\s*C\b\.?", re.IGNORECASE)
_WRITTEN_FORM = re.compile(
    r"(^|[\s,]+)(S\.?\s?R\.?\s?L\.?(\s?-\s?D)?|S\.?\s?A\.?|S\.?\s?N\.?\s?C\.?|S\.?\s?C\.?\s?S\.?|S\.?\s?C\.?\s?A\.?|R\.?\s?A\.?"
    r"|SOCIETATEA? CU R[AĂ]SPUNDERE LIMITAT[AĂ]|SOCIETATEA? PE AC[TŢȚ]IUNI)\s*$",
    re.IGNORECASE,
)
# Words that may stand with "debtor" in the debtor's own role. "Creditor al debitorului" is not one.
_DEBTOR = frozenset({"DEBITOR", "DEBITOARE"})
_PROCEDURAL = frozenset("INTIMAT APELANT RECURENT CONTESTATOR PETENT REVIZUENT INTERVENIENT PARAT RECLAMANT".split())
# What XML 1.0 does not allow. The service sends such characters, and one of them makes the whole answer unreadable.
_CONTROL_BYTES = bytes(set(range(32)) - set(b"\t\n\r"))
_REFERENCE = re.compile(rb"&#(?:x([0-9a-fA-F]+)|([0-9]+));")
# What a search or its answer can fail with.
_FAILURES = (httpx.HTTPError, ValueError)

logger = logging.getLogger(__name__)


@dataclass
class _Record:
    """One case as the service sends it, without its free text."""

    number: str
    court: str
    # None: the service gives no date that can be read.
    day: date | None
    category: str
    stage: str
    insolvency: bool
    # Each party's normalized name and role. Only the company's own role may be published.
    parties: list[tuple[str, str]]


@dataclass
class _Case:
    """The company's case at one court, from all its records."""

    number: str
    court: str
    day: date | None
    category: str
    stage: str
    roles: list[str]
    insolvency: bool = False
    # One record shows both an insolvency and the company as the debtor.
    own_insolvency: bool = False


def _is_debtor(role: str) -> bool:
    # What follows "prin" says who acts for the party.
    words = set(re.findall(r"\w+", _fold(role).partition(" PRIN ")[0]))
    return bool(words & _DEBTOR) and words <= _DEBTOR | _PROCEDURAL


def _today() -> date:
    return datetime.now(ZoneInfo("Europe/Bucharest")).date()


def _fold(text: str) -> str:
    """Uppercase without diacritics, whether written with a cedilla or a comma."""
    return "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char)).upper()


def normalize_name(name: str) -> str:
    """Reduce the spellings of one company's name to the same text."""
    text = " ".join(re.findall(r"[^\W_]+", _fold(name)))
    # First, so that "S.C. A.B." is not read as the legal form "S.C.A.".
    text = re.sub(r"^(S C|SC)\b ?", "", text)
    text = re.sub(r"\bSOCIETATEA? CU RASPUNDERE LIMITATA\b|\bS R L\b", "SRL", text)
    text = re.sub(r"\bSOCIETATEA? PE ACTIUNI\b|\bS A\b", "SA", text)
    return re.sub(r"\b(S N C|S C S|S C A|R A)\b", lambda form: form[0].replace(" ", ""), text)


def _without_status(company_name: str) -> str:
    """The name as written, without quotes and without a status such as "- in insolventa" at its end."""
    name = " ".join(_QUOTES.sub(" ", unicodedata.normalize("NFC", company_name)).split())
    # One character for one, so that a position in the folded name is the same position in the name.
    plain = "".join(_fold(char)[:1] or char for char in name)
    status = _OWN_STATUS.search(plain)
    return name[: status.start()] if status else name


def name_searched(company_name: str) -> str:
    """What decides which cases are matched: two names with the same result find the same cases."""
    return normalize_name(_without_status(company_name))


def _search_term(company_name: str) -> str:
    """The name without "SC" and legal form, which parties are written with in many ways.

    The service ignores diacritics. Punctuation is kept as the company writes it.
    """
    return _WRITTEN_FORM.sub("", _WRITTEN_PREFIX.sub("", company_name.strip())).strip(" ,-")


def _is_company(party: str, company: str) -> bool:
    """Whether a normalized party name is the company, possibly followed by its status or representative."""
    if party == company:
        return True
    return party.startswith(f"{company} ") and _PARTY_SUFFIX.match(party, len(company) + 1) is not None


def _is_unclear(party: str, company: str) -> bool:
    """Whether a normalized party name may be the company, though it is not one `_is_company` accepts.

    Either the company's name without its legal form, possibly followed by a status, or its name and
    form followed by other words, such as a place.
    """
    if _is_company(party, company):
        return False
    bare = _NAME_FORM.sub("", company)
    if bare != company and _is_company(party, bare):
        return True
    # "SRL D" is another legal form, not "SRL" followed by a word.
    return bare != company and party.startswith(f"{company} ") and not f"{party} ".startswith(f"{company} D ")


def _months_before(day: date, months: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def _soap_request(term: str, window: tuple[date, date] | None = None) -> bytes:
    dates = ""
    if window:
        first, last = window
        dates = f"<dataStart>{first}T00:00:00</dataStart><dataStop>{last}T23:59:59</dataStop>"
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
        f'<CautareDosare xmlns="{_NAMESPACE}"><numeParte>{escape(term)}</numeParte>'
        f'<institutie xsi:nil="true"/>{dates}</CautareDosare></soap:Body></soap:Envelope>'
    ).encode()


def _text(element: Element, tag: str) -> str:
    return (element.findtext(f"{{{_NAMESPACE}}}{tag}") or "").strip()


def _day(text: str) -> date | None:
    try:
        day = date.fromisoformat(text[:10])
    except ValueError:
        return None
    # The first day there is stands for no date in the service's programming language.
    return day if day > date.min else None


def _record(dossier: Element) -> _Record:
    number, court = _text(dossier, "numar"), _text(dossier, "institutie")
    if not number or not court:
        raise ValueError("a case has no number or court")
    parties = [
        (normalize_name(_text(party, "nume")), _text(party, "calitateParte"))
        for party in dossier.iterfind(f"{{{_NAMESPACE}}}parti/{{{_NAMESPACE}}}DosarParte")
    ]
    # Every case seen live has parties: without them the company could not be found in it.
    if not parties:
        raise ValueError("a case has no parties")
    category = _text(dossier, "categorieCazNume")
    # The subject is free text that can name people, so it is only searched, never kept.
    about = _fold(f"{category} {_text(dossier, 'obiect')}")
    return _Record(
        number=number,
        court=court,
        day=_day(_text(dossier, "data")),
        category=category,
        stage=_text(dossier, "stadiuProcesualNume"),
        insolvency="FALIMENT" in about or "INSOLVENT" in about,
        parties=parties,
    )


def _allowed(reference: re.Match[bytes]) -> bytes:
    """The reference as it is, or nothing if XML does not allow its character."""
    hexadecimal, decimal = reference.groups()
    digits = (hexadecimal or decimal).lstrip(b"0")
    # The highest character has seven decimal digits.
    code = int(digits or b"0", 16 if hexadecimal else 10) if len(digits) <= 7 else 0
    allowed = code in (9, 10, 13) or 0x20 <= code <= 0xD7FF or 0xE000 <= code <= 0xFFFD or 0x10000 <= code <= 0x10FFFF
    return reference[0] if allowed else b""


def _readable(body: bytes) -> bytes:
    """The answer, which is in UTF-8, without the characters that XML does not allow."""
    return _REFERENCE.sub(_allowed, body.translate(None, _CONTROL_BYTES))


def _records(body: bytes) -> list[_Record]:
    try:
        root = ElementTree.fromstring(_readable(body))
    # The parser raises more than its own error, such as LookupError for an unknown encoding.
    except Exception as error:
        raise ValueError("the answer is not readable XML") from error
    response = root.find(f".//{{{_NAMESPACE}}}CautareDosareResponse")
    if response is None:
        raise ValueError("not an answer to the search")
    # With no matching case the response is empty, without even a result element.
    result = response.find(f"{{{_NAMESPACE}}}CautareDosareResult")
    if result is None:
        if len(response):
            raise ValueError("the answer has no result")
        return []
    if any(child.tag != f"{{{_NAMESPACE}}}Dosar" for child in result):
        raise ValueError("the result holds something else than cases")
    return [_record(dossier) for dossier in result]


def _matched_cases(records: list[_Record], company: str, since: date) -> tuple[list[_Case], int, int]:
    """The company's cases, and counts of other cases that only may be its own.

    A matched case older than `since` is kept only if it is the company's own insolvency. One without a date may
    be recent, so it is kept.
    The counts are of the unclear matches since `since`, and of the insolvencies of any age in which
    an unclear match is the debtor.
    """
    cases: dict[tuple[str, str], _Case] = {}
    unclear: set[tuple[str, str]] = set()
    unclear_insolvencies: set[tuple[str, str]] = set()
    for record in records:
        key = (record.number, record.court)
        roles = [role for name, role in record.parties if _is_company(name, company)]
        if not roles:
            unclear_roles = [role for name, role in record.parties if _is_unclear(name, company)]
            if unclear_roles and (record.day is None or record.day >= since):
                unclear.add(key)
            if record.insolvency and any(map(_is_debtor, unclear_roles)):
                unclear_insolvencies.add(key)
            continue
        case = cases.setdefault(
            key,
            _Case(
                number=record.number,
                court=record.court,
                day=record.day,
                category=record.category,
                stage=record.stage,
                roles=[],
            ),
        )
        if record.day and (case.day is None or record.day > case.day):
            case.day, case.category, case.stage = record.day, record.category, record.stage
        case.roles = list(dict.fromkeys([*case.roles, *filter(None, roles)]))
        case.insolvency |= record.insolvency
        case.own_insolvency |= record.insolvency and any(map(_is_debtor, roles))
    kept = [case for case in cases.values() if case.own_insolvency or case.day is None or case.day >= since]
    # Own insolvency cases first, then the newest. Those without a date are last.
    kept.sort(key=lambda case: (case.own_insolvency, case.day or date.min), reverse=True)
    return kept, len(unclear - cases.keys()), len(unclear_insolvencies - cases.keys())


def _facts(cases: list[_Case], unclear: int, unclear_insolvencies: int, since: date, today: date) -> list[Fact]:
    retrieved_at = datetime.now(UTC)

    def fact(key: str, value: str | int, number: int | None = None) -> Fact:
        fact_id = f"{_SOURCE}.{key}" if number is None else f"{_SOURCE}.{key}.{number}"
        return Fact(
            id=fact_id,
            key=key,
            value=value,
            source=_SOURCE,
            source_url=PORTAL_URL,
            retrieved_at=retrieved_at,
            as_of=today,
        )

    facts = [
        # The cases since `searched_from`, plus the own insolvency cases found from any earlier time.
        fact("case_count", len(cases)),
        fact("own_insolvency_count", sum(case.own_insolvency for case in cases)),
        fact("unclear_match_count", unclear),
        fact("unclear_insolvency_count", unclear_insolvencies),
        fact("searched_from", since.isoformat()),
    ]
    for number, case in enumerate(cases[:LISTED_CASES], 1):
        values = {
            "case_number": case.number,
            "case_court": case.court,
            "case_date": case.day.isoformat() if case.day else "",
            "case_category": case.category,
            "case_stage": case.stage,
            "case_role": ", ".join(case.roles),
            "case_insolvency": ("own" if case.own_insolvency else "other") if case.insolvency else "",
        }
        facts += [fact(key, value, number) for key, value in values.items() if value]
    return facts


async def _search(
    client: httpx.AsyncClient, term: str, seconds: float, window: tuple[date, date] | None = None
) -> list[_Record]:
    body = await request(
        client,
        "POST",
        SEARCH_URL,
        request_timeout=seconds,
        # A search that is too slow once will be too slow again.
        give_up=_is_too_slow,
        content=_soap_request(term, window),
        headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{_NAMESPACE}/CautareDosare"'},
    )
    # Large answers take seconds to read, and the bot answers others meanwhile.
    return await asyncio.to_thread(_records, body)


def _is_too_slow(error: Exception) -> bool:
    """Whether the client, or the gateway in front of the service (524), stopped waiting."""
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code == 524
    return isinstance(error, (httpx.TimeoutException, TimeoutError))


@dataclass
class _Windows:
    """What the searches of single periods found."""

    records: list[_Record]
    # The first day that any answer covers. None: there was no answer.
    first: date | None = None
    # Every window was answered with all its cases.
    complete: bool = True


async def _search_windows(
    client: httpx.AsyncClient, term: str, start: date, stop: date, months: int, deadline: float
) -> _Windows:
    """Search from `start` to `stop`, so many months at a time and the newest first.

    The search ends when the event loop's clock shows `deadline`.
    """
    found = _Windows([])
    slots = asyncio.Semaphore(_WINDOWS_AT_ONCE)

    async def search(first: date, last: date) -> None:
        async with slots:
            try:
                records = await _search(client, term, _WINDOW_TIMEOUT_SECONDS, (first, last))
            except _FAILURES as error:
                log_failure(logger, _SOURCE, error)
                found.complete = False
                return
        found.records += records
        found.first = min(found.first or first, first)
        if len(records) < _CAP:
            return
        if first == last:
            found.complete = False
            return
        middle = first + (last - first) // 2
        group.create_task(search(middle + timedelta(days=1), last))
        group.create_task(search(first, middle))

    # Neighbouring windows share a day so that nothing falls between them. Cases found twice are merged later.
    last, count = stop, 0
    try:
        # A task group cancels and waits for every window before it lets an exception out.
        async with asyncio.timeout_at(deadline), asyncio.TaskGroup() as group:
            while last > start:
                count += 1
                first = max(_months_before(stop, count * months), start)
                group.create_task(search(first, last))
                last = first
    except TimeoutError as error:
        log_failure(logger, _SOURCE, error)
        found.complete = False
    return found


async def _search_all(client: httpx.AsyncClient, term: str, today: date) -> tuple[list[_Record], date, bool] | None:
    """The cases found, the day from which on all kinds were searched, and whether some may be missing.

    None: no search was answered.
    """
    deadline = asyncio.get_running_loop().time() + _TOTAL_SECONDS
    since = _months_before(today, _YEARS * 12)
    try:
        async with asyncio.timeout(_UNDATED_SECONDS):
            records = await _search(client, term, _TIMEOUT_SECONDS)
    except (httpx.HTTPError, TimeoutError) as error:
        if not _is_too_slow(error):
            raise
        log_failure(logger, _SOURCE, error)
        windows = await _search_windows(client, term, since, today, 1, deadline)
        # Accepted gap: own insolvency cases filed before `since` are missed, unlike in the undated search.
        return (windows.records, windows.first, True) if windows.first else None
    if len(records) < _CAP:
        return records, since, False
    # The answer holds mostly the oldest cases, but not in strict order, so nothing says which ones it leaves out.
    # The last three years come first: if the time runs out, the oldest years are missing.
    recent = await _search_windows(client, term, since, today, 1, deadline)
    older = await _search_windows(client, term, _HISTORY_START, since, 12, deadline)
    complete = recent.complete and older.complete
    if recent.first and all(record.day is None or record.day < since for record in records):
        # Without its oldest months, the search starts later than it should.
        since = max(since, recent.first)
    return records + recent.records + older.records, since, not complete


async def fetch_cases(client: httpx.AsyncClient, company_name: str) -> SourceResult:
    """Return the cases that name the company as a party, matched by name.

    These are the cases of the last three years and the own insolvency cases of any age. The result is partial if
    the service did not give all of them within the time there is.
    """
    today = _today()
    failed = SourceResult(source=_SOURCE, status="failed", facts=[])
    try:
        name = _without_status(company_name)
        term = _search_term(name)
        if not term:
            raise ValueError("there is no name to search for")
        found = await _search_all(client, term, today)
        if found is None:
            return failed
        records, since, partial = found
        cases, unclear, unclear_insolvencies = _matched_cases(records, normalize_name(name), since)
    except _FAILURES as error:
        log_failure(logger, _SOURCE, error)
        return failed
    facts = _facts(cases, unclear, unclear_insolvencies, since, today)
    return SourceResult(
        source=_SOURCE,
        status="ok",
        facts=facts,
        partial=partial,
        url=PORTAL_URL,
        retrieved_at=datetime.now(UTC),
        as_of=today,
        case_keys=[CaseKey(case.number, case.court, case.own_insolvency, case.day) for case in cases],
    )
