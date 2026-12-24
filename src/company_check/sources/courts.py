"""Court cases from portal.just.ro, which can be searched only by the name of a party."""

import asyncio
import calendar
import logging
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Literal, NamedTuple, get_args
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import httpx
from defusedxml import ElementTree

from company_check.models import CaseKey, CategoryCount, CourtOverview, CourtParty, Fact, SourceResult
from company_check.names import NAME_FORM, fold_upper, normalize_name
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
# The most requests at once in the whole process, and in one search, so that no company keeps the others waiting long.
_REQUESTS_AT_ONCE = 3
_slots = asyncio.Semaphore(_REQUESTS_AT_ONCE)
# A search of single periods stops after this many failures in a row: the service is down or overloaded.
_MAX_FAILURES = 5
# The timeouts above are for a silent service. These are for all the undated search takes, and for all of it.
_UNDATED_SECONDS = 60
_TOTAL_SECONDS = 95
_YEARS = 3
# Before and after these days there are only cases with a mistyped date. One search each finds them.
_HISTORY_START = date(1990, 1, 1)
_FIRST_DAY = date(1800, 1, 1)
_LAST_DAY = date(2100, 1, 1)
# The most cases the service returns for one search.
_CAP = 1000
# How many of the cases become facts. The others only have a key.
LISTED_CASES = 20
# How many of the suing parties, and of the creditors, are named, and in how many characters. A
# company can have thousands of them.
_NAMED_PARTIES = 100
_NAME_LENGTH = 120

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
# What stands around names, or parts of them.
_QUOTES = re.compile("''|[\"\u201c\u201d\u201e\u00ab\u00bb]")
# Matched against names as written, to build the search term.
_WRITTEN_PREFIX = re.compile(r"^\W*S\.?\s*C\b\.?", re.IGNORECASE)
_WRITTEN_FORM = re.compile(
    r"(^|[\s,]+)(S\.?\s?R\.?\s?L\.?(\s?-\s?D)?|S\.?\s?A\.?|S\.?\s?N\.?\s?C\.?|S\.?\s?C\.?\s?S\.?|S\.?\s?C\.?\s?A\.?|R\.?\s?A\.?"
    r"|SOCIETATEA? CU R[AĂ]SPUNDERE LIMITAT[AĂ]|SOCIETATEA? PE AC[TŢȚ]IUNI)\s*$",
    re.IGNORECASE,
)
# A number with the court and the year, which stands for one case at every court. More can follow, such as "/a1".
_FULL_NUMBER = re.compile(r"\d+/\d+/\d{4}(?!\d)")
# Words that may stand with "debtor" in the debtor's own role. "Creditor al debitorului" is not one.
_DEBTOR = frozenset({"DEBITOR", "DEBITOARE"})
_PROCEDURAL = frozenset("INTIMAT APELANT RECURENT CONTESTATOR PETENT REVIZUENT INTERVENIENT PARAT RECLAMANT".split())
# What the roles of a party say about who started a case, in capitals and without diacritics.
_CLAIMANT = frozenset({"RECLAMANT", "RECLAMANTA"})
_PETITIONER = frozenset({"PETENT", "PETENTA", "CONTESTATOR", "CONTESTATOARE"})
_DEFENDANT = frozenset({"PARAT", "PARATA"})
_CREDITOR = frozenset({"CREDITOR", "CREDITOARE"})
_APPEAL = frozenset({"APELANT", "APELANTA", "RECURENT", "RECURENTA"})
_RESPONDENT = frozenset({"INTIMAT", "INTIMATA"})
# With one of these, the role is not the party's own claim or defence.
_ACTING = frozenset({"LICHIDATOR", "ADMINISTRATOR", "REPREZENTANT", "MANDATAR", "CURATOR", "INTERVENIENT"})
# These may stand before the company's own name.
_TITLES = frozenset({"SOCIETATEA", "SOCIETATE", "COMERCIALA", "SC", "DEBITOAREA", "DEBITORUL"})
# What follows a party's name after one of these says who acts for it, or where it is.
_AFTER_NAME = re.compile(
    r"(^|[\s,(\-]+)((?P<by>prin)|(legal\s+)?reprezentat[aă]?\s+(de|prin)|cu\s+(sediul|domiciliul|dom\b\.?\s*ales)"
    r"|domiciliat[aă]?\s+[iî]n)\b",
    re.IGNORECASE,
)
# "Prin" can also be a part of a name, such as "Prin noi înșine". It is one if nothing but these stands before it,
_KINDS_OF_PARTY = frozenset(
    "S C SC SOCIETATEA SOCIETATE COMERCIALA FIRMA ASOCIATIA FUNDATIA ORGANIZATIA SINDICATUL UNIUNEA FEDERATIA LIGA "
    "COOPERATIVA INTREPRINDEREA CLUBUL CENTRUL PARTIDUL".split()
)
# unless one of these follows.
_REPRESENTATIVE = re.compile(
    r"\W*(av|avocat\w*|c\W?a|cab\w*|sca|mandatar\w*|reprezentant\w*|repr|administrator\w*|lichidator\w*|curator\w*"
    r"|consilier\w*|primar\w*|director\w*|pre[sșş]edinte\w*|tutore\w*|procurator\w*|[iî]mputernicit\w*)\b",
    re.IGNORECASE,
)
# What XML 1.0 does not allow. The service sends such characters, and one of them makes the whole answer unreadable.
# Those that separate something become a space, so that no two words become one.
_SEPARATORS = b"\x0b\x0c\x1c\x1d\x1e\x1f"
_CONTROL_BYTES = bytes(set(range(32)) - set(b"\t\n\r") - set(_SEPARATORS))
_TO_SPACES = bytes.maketrans(_SEPARATORS, b" " * len(_SEPARATORS))
_NONCHARACTERS = ("\ufffe".encode(), "\uffff".encode())
_REFERENCE = re.compile(rb"&#(?:x([0-9a-fA-F]+)|([0-9]+));")
# What a search or its answer can fail with.
_FAILURES = (httpx.HTTPError, ValueError)

logger = logging.getLogger(__name__)


@dataclass
class _Claimant:
    """Another party's part in one record of a case that may be against the company."""

    # The normalized name.
    key: str
    # As the court writes it.
    name: str
    # Whether the party claims something, whatever else its role says.
    sues: bool
    # Whether it is a creditor in an insolvency.
    creditor: bool
    # The name may be the company's own.
    unclear: bool
    # It is the company's name without the legal form, so it may also be its owner's.
    formless: bool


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
    # The company's own roles, and those of a party whose name may be the company's.
    roles: list[str]
    unclear_roles: list[str]
    claimants: list[_Claimant]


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


def _is_first_instance(stage: str) -> bool:
    return fold_upper(stage).strip() == "FOND"


def _is_criminal(category: str) -> bool:
    return fold_upper(category).startswith("PENAL")


def _role_words(role: str) -> set[str]:
    # What follows "prin" says who acts for the party.
    return set(re.findall(r"\w+", fold_upper(role).partition(" PRIN ")[0]))


def _sides(role: str, stage: str, insolvency: bool) -> tuple[bool, bool]:
    """Whether a party with this role claims something, and whether something is claimed from it."""
    words, first = _role_words(role), _is_first_instance(stage)
    if words & _ACTING:
        return False, False
    appeal = words & (_APPEAL | _RESPONDENT)
    # Later than at first instance, these may also be the roles in the appeal itself.
    claimant = words & (_CLAIMANT | _PETITIONER if first or appeal else _CLAIMANT)
    defendant = words & _DEFENDANT
    if not claimant and not defendant and first and not insolvency:
        # In an insolvency, creditors, debtor and respondents are not two sides of a suit.
        if not appeal:
            claimant, defendant = words & _CREDITOR, words & _DEBTOR
        elif not words & (_APPEAL | _CREDITOR | _DEBTOR):
            defendant = words & _RESPONDENT
    return bool(claimant), bool(defendant)


def _claims(role: str, stage: str, insolvency: bool) -> bool | None:
    """Whether a party with this role started the case, or it was brought against it. None: the role does not say."""
    claimant, defendant = _sides(role, stage, insolvency)
    return None if claimant == defendant else claimant


def _is_creditor(role: str) -> bool:
    words = _role_words(role)
    return bool(words & _CREDITOR) and not words & _ACTING


def _is_debtor(role: str) -> bool:
    words = _role_words(role)
    return bool(words & _DEBTOR) and words <= _DEBTOR | _PROCEDURAL


def _today() -> date:
    return datetime.now(ZoneInfo("Europe/Bucharest")).date()


def _without_status(company_name: str) -> str:
    """The name as written, without quotes and without a status such as "- in insolventa" at its end."""
    name = " ".join(_QUOTES.sub(" ", unicodedata.normalize("NFC", company_name)).split())
    # One character for one, so that a position in the folded name is the same position in the name.
    plain = "".join(fold_upper(char)[:1] or char for char in name)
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
    bare = NAME_FORM.sub("", company)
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


def _without_details(written: str) -> str:
    """A party's name without who acts for it and where it is, and otherwise as the court writes it."""
    text = unicodedata.normalize("NFC", written)
    for after in _AFTER_NAME.finditer(text):
        name = text[: after.start()]
        named = not _KINDS_OF_PARTY.issuperset(re.findall(r"\w+", fold_upper(name)))
        if not after["by"] or named or _REPRESENTATIVE.match(text, after.end()):
            return name
    return text


def _party_name(written: str) -> str:
    """A party's name as the court writes it, without its status, address, who acts for it, and invisible characters."""
    # Those of the category "Cf" show nothing, but can turn the text around them. The others separate.
    text = "".join(char for char in _without_details(written) if unicodedata.category(char) != "Cf")
    return _without_status("".join(" " if unicodedata.category(char)[0] == "C" else char for char in text))


def _may_be_company(party: str, company: str) -> bool:
    if _is_company(party, company) or _is_unclear(party, company):
        return True
    before, found, _ = f" {party} ".partition(f" {company} ")
    return bool(found) and _TITLES.issuperset(before.split())


def _claimants(
    parties: list[tuple[str, str]], roles: list[str], company: str, category: str, stage: str, insolvency: bool
) -> list[_Claimant]:
    """The other parties of a record, given as written name and role, if the case may be against the company.

    In the company's own insolvency its role as the debtor decides, whatever other roles it has there.
    """
    if not roles or _is_criminal(category):
        return []
    if not (insolvency and any(map(_is_debtor, roles))):
        if any(_claims(role, stage, insolvency) for role in roles):
            return []
        if insolvency and any(_role_words(role) & _CREDITOR for role in roles):
            return []
    bare = NAME_FORM.sub("", company)
    found = []
    for written, role in parties:
        sues, _ = _sides(role, stage, insolvency)
        creditor = insolvency and _is_creditor(role)
        party = normalize_name(written)
        if not (sues or creditor) or _is_company(party, company):
            continue
        name = _party_name(written)
        if key := normalize_name(name):
            formless = bare != company and normalize_name(_without_details(written)) == bare
            found.append(_Claimant(key, name, sues, creditor, _may_be_company(party, company), formless))
    return found


def _record(dossier: Element, company: str) -> _Record:
    number, court = _text(dossier, "numar"), _text(dossier, "institutie")
    if not number or not court:
        raise ValueError("a case has no number or court")
    parties = [
        (_text(party, "nume"), _text(party, "calitateParte"))
        for party in dossier.iterfind(f"{{{_NAMESPACE}}}parti/{{{_NAMESPACE}}}DosarParte")
    ]
    # Every case seen live has parties: without them the company could not be found in it.
    if not parties:
        raise ValueError("a case has no parties")
    category, stage = _text(dossier, "categorieCazNume"), _text(dossier, "stadiuProcesualNume")
    # The subject is free text that can name people, so it is only searched, never kept.
    about = fold_upper(f"{category} {_text(dossier, 'obiect')}")
    insolvency = "FALIMENT" in about or "INSOLVENT" in about
    names = [(normalize_name(name), role) for name, role in parties]
    roles = [role for name, role in names if _is_company(name, company)]
    # Of the other parties only what may be needed is kept.
    return _Record(
        number=number,
        court=court,
        day=_day(_text(dossier, "data")),
        category=category,
        stage=stage,
        insolvency=insolvency,
        roles=roles,
        unclear_roles=[] if roles else [role for name, role in names if _is_unclear(name, company)],
        claimants=_claimants(parties, roles, company, category, stage, insolvency),
    )


def _allowed(reference: re.Match[bytes]) -> bytes:
    """The reference as it is, or nothing if XML does not allow its character."""
    hexadecimal, decimal = reference.groups()
    digits = (hexadecimal or decimal).lstrip(b"0")
    # The highest character has seven decimal digits.
    code = int(digits or b"0", 16 if hexadecimal else 10) if len(digits) <= 7 else 0
    if code < 32 and code in _SEPARATORS:
        return b" "
    allowed = code in (9, 10, 13) or 0x20 <= code <= 0xD7FF or 0xE000 <= code <= 0xFFFD or 0x10000 <= code <= 0x10FFFF
    return reference[0] if allowed else b""


def _readable(body: bytes) -> bytes:
    """The answer, which is in UTF-8, without the characters that XML does not allow."""
    body = body.translate(_TO_SPACES, _CONTROL_BYTES)
    for character in _NONCHARACTERS:
        body = body.replace(character, b"")
    return _REFERENCE.sub(_allowed, body)


def _records(body: bytes, company: str) -> list[_Record]:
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
    return [_record(dossier, company) for dossier in result]


def _matched_cases(records: list[_Record], since: date) -> tuple[list[_Case], int, int]:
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
        if not record.roles:
            if record.unclear_roles and (record.day is None or record.day >= since):
                unclear.add(key)
            if record.insolvency and any(map(_is_debtor, record.unclear_roles)):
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
        case.roles = list(dict.fromkeys([*case.roles, *filter(None, record.roles)]))
        case.insolvency |= record.insolvency
        case.own_insolvency |= record.insolvency and any(map(_is_debtor, record.roles))
    kept = [case for case in cases.values() if case.own_insolvency or case.day is None or case.day >= since]
    # Own insolvency cases first, then the newest. Those without a date are last.
    kept.sort(key=lambda case: (case.own_insolvency, case.day or date.min), reverse=True)
    return kept, len(unclear - cases.keys()), len(unclear_insolvencies - cases.keys())


type _Group = Literal["started", "against", "own_insolvency", "creditor", "criminal", "other"]


def _group(case: _Case, records: list[_Record]) -> _Group:
    """What the company's part in the case is, from all the records with its number, at any court and of any age."""
    if case.own_insolvency:
        return "own_insolvency"
    if _is_criminal(case.category):
        return "criminal"
    insolvency = any(record.insolvency for record in records)
    if insolvency and any(_role_words(role) & _CREDITOR for record in records for role in record.roles):
        return "creditor"
    # Who started a case shows at first instance. A later record counts only if that one is missing or does not say.
    for first in (True, False):
        found = {
            claims
            for record in records
            if _is_first_instance(record.stage) == first
            for role in record.roles
            if (claims := _claims(role, record.stage, insolvency)) is not None
        }
        if found:
            return "other" if len(found) > 1 else "started" if found.pop() else "against"
    return "other"


def _shortened(name: str) -> str:
    return name if len(name) <= _NAME_LENGTH else name[: _NAME_LENGTH - 1].rstrip() + "\u2026"


class _Parties(NamedTuple):
    listed: list[CourtParty]
    more: int
    # How many names may be the company's own.
    left_out: int


def _parties(claimants: Iterable[tuple[_Case, _Claimant, bool]], today: date) -> _Parties:
    """The parties by name, those with the most cases first. The flag says whether a party may be named."""
    # A case can list a party more than once.
    found: dict[str, dict[tuple[str, str], _Case]] = {}
    spellings: dict[str, Counter[str]] = {}
    left_out: set[str] = set()
    for case, party, named in claimants:
        if not named:
            left_out.add(party.key)
            continue
        found.setdefault(party.key, {})[case.number, case.court] = case
        spellings.setdefault(party.key, Counter())[party.name] += 1
    parties = [
        CourtParty(
            name=_shortened(min(counted := spellings[key], key=lambda name: (-counted[name], name))),
            cases=len(cases),
            # A date in the future is mistyped.
            latest=max((case.day for case in cases.values() if case.day and case.day <= today), default=None),
        )
        for key, cases in found.items()
    ]
    parties.sort(key=lambda party: (-party.cases, -(party.latest or date.min).toordinal(), party.name))
    return _Parties(parties[:_NAMED_PARTIES], len(parties[_NAMED_PARTIES:]), len(left_out))


def _claiming(
    against: list[_Case], own: list[_Case], by_number: dict[str, list[_Record]], today: date
) -> dict[str, object]:
    """Who sues the company and who is a creditor in its insolvency, as the fields of an overview."""
    suing, creditors = [], []
    suing_unnamed = creditors_unnamed = 0
    for case in [*against, *own]:
        is_own = case.own_insolvency
        records = by_number[case.number]
        claimants = [party for record in records for party in record.claimants]
        # An owner may sue the company that bears the owner's name. In an insolvency it is more likely the company.
        sues = [
            (case, party, not party.unclear or (party.formless and not is_own)) for party in claimants if party.sues
        ]
        # Old numbers have no court or year, so another court can use one for an insolvency that is not the company's.
        # In the other records of its own insolvency the company can have any role, such as a respondent in an appeal.
        one_case = _FULL_NUMBER.match(case.number)
        owed = [
            (case, party, not party.unclear)
            for record in records
            if is_own and (one_case or record.court == case.court)
            for party in record.claimants
            if party.creditor
        ]
        suing += sues
        creditors += owed
        named_owed = any(named for *_, named in owed)
        suing_unnamed += not named_owed and not any(named for *_, named in sues)
        creditors_unnamed += is_own and not named_owed
    return {
        **dict(zip(("suing", "suing_more", "suing_left_out"), _parties(suing, today), strict=True)),
        "suing_unnamed": suing_unnamed,
        **dict(zip(("creditors", "creditors_more", "creditors_left_out"), _parties(creditors, today), strict=True)),
        "creditors_unnamed": creditors_unnamed,
    }


def _overview(cases: list[_Case], records: list[_Record], today: date) -> CourtOverview:
    """Who started the company's cases, what they are about, and who sues it."""
    by_number: dict[str, list[_Record]] = {}
    for record in records:
        if record.roles:
            by_number.setdefault(record.number, []).append(record)
    groups: dict[_Group, list[_Case]] = {}
    for case in cases:
        groups.setdefault(_group(case, by_number[case.number]), []).append(case)
    categories = Counter(case.category for case in cases)
    return CourtOverview(
        total=len(cases),
        **{group: len(groups.get(group, ())) for group in get_args(_Group.__value__)},
        categories=[CategoryCount(*found) for found in sorted(categories.items(), key=lambda c: (-c[1], c[0]))],
        **_claiming(groups.get("against", []), groups.get("own_insolvency", []), by_number, today),
    )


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


@dataclass
class _Query:
    client: httpx.AsyncClient
    term: str
    # The company's normalized name.
    company: str


async def _search(
    query: _Query, seconds: float, window: tuple[date, date] | None = None, limit: float | None = None
) -> list[_Record]:
    """One search. `limit` is for all that it takes, once it is this search's turn."""
    async with _slots, asyncio.timeout(limit):
        body = await request(
            query.client,
            "POST",
            SEARCH_URL,
            request_timeout=seconds,
            # A search that is too slow once will be too slow again.
            give_up=_is_too_slow,
            content=_soap_request(query.term, window),
            headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{_NAMESPACE}/CautareDosare"'},
        )
    # Large answers take seconds to read, and the bot answers others meanwhile.
    return await asyncio.to_thread(_records, body, query.company)


def _is_too_slow(error: Exception) -> bool:
    """Whether the client, or the gateway in front of the service (524), stopped waiting."""
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code == 524
    return isinstance(error, (httpx.TimeoutException, TimeoutError))


@dataclass
class _Windows:
    """What the searches of single periods found."""

    records: list[_Record] = field(default_factory=list)
    # The first day before today that any answer covers. None: there was no such answer.
    first: date | None = None
    # Every window was answered with all its cases.
    complete: bool = True
    failures_in_a_row: int = 0

    @property
    def stopped(self) -> bool:
        return self.failures_in_a_row >= _MAX_FAILURES


def _windows(start: date, stop: date, months: int) -> list[tuple[date, date]]:
    """The periods from `start` to `stop`, of so many months each and the newest first.

    Neighbouring ones share a day so that nothing falls between them. Cases found twice are merged later.
    """
    windows, last = [], stop
    while last > start:
        first = max(_months_before(stop, (len(windows) + 1) * months), start)
        windows.append((first, last))
        last = first
    return windows


async def _search_windows(query: _Query, windows: list[tuple[date, date]], today: date, deadline: float) -> _Windows:
    """Search the periods in this order, until the event loop's clock shows `deadline` or too many fail."""
    found = _Windows()
    slots = asyncio.Semaphore(_REQUESTS_AT_ONCE)

    async def search(first: date, last: date) -> None:
        async with slots:
            if found.stopped:
                found.complete = False
                return
            try:
                records = await _search(query, _WINDOW_TIMEOUT_SECONDS, (first, last))
            except _FAILURES as error:
                log_failure(logger, _SOURCE, error)
                found.complete = False
                found.failures_in_a_row += 1
                return
        if not found.stopped:
            found.failures_in_a_row = 0
        found.records += records
        if first < today:
            found.first = min(found.first or first, first)
        if len(records) < _CAP:
            return
        if first == last:
            found.complete = False
            return
        middle = first + (last - first) // 2
        group.create_task(search(middle + timedelta(days=1), last))
        group.create_task(search(first, middle))

    try:
        # A task group cancels and waits for every window before it lets an exception out.
        async with asyncio.timeout_at(deadline), asyncio.TaskGroup() as group:
            for first, last in windows:
                group.create_task(search(first, last))
    except TimeoutError as error:
        log_failure(logger, _SOURCE, error)
        found.complete = False
    return found


async def _search_all(query: _Query, today: date) -> tuple[list[_Record], date, bool] | None:
    """The cases found, the day from which on all kinds were searched, and whether some may be missing.

    None: no search that covers the last three years was answered.
    """
    deadline = asyncio.get_running_loop().time() + _TOTAL_SECONDS
    since = _months_before(today, _YEARS * 12)
    recently = [*_windows(since, today, 1), (today, _LAST_DAY)]
    try:
        # The deadline also ends the wait for a turn.
        async with asyncio.timeout_at(deadline):
            records = await _search(query, _TIMEOUT_SECONDS, limit=_UNDATED_SECONDS)
    except (httpx.HTTPError, TimeoutError) as error:
        if not _is_too_slow(error):
            raise
        log_failure(logger, _SOURCE, error)
        windows = await _search_windows(query, recently, today, deadline)
        # Accepted gap: own insolvency cases filed before `since` are missed, unlike in the undated search.
        return (windows.records, windows.first, True) if windows.first else None
    if len(records) < _CAP:
        return records, since, False
    # The answer holds mostly the oldest cases, but not in strict order, so nothing says which ones it leaves out.
    # The last three years come first: if the time runs out, the oldest years are missing.
    recent = await _search_windows(query, recently, today, deadline)
    if recent.first is None:
        return None
    older = _Windows(complete=False)
    if not recent.stopped:
        earlier = [*_windows(_HISTORY_START, since, 12), (_FIRST_DAY, _HISTORY_START)]
        older = await _search_windows(query, earlier, today, deadline)
    if all(record.day is None or record.day < since for record in records):
        # Without its oldest months, the search starts later than it should.
        since = max(since, recent.first)
    return records + recent.records + older.records, since, not (recent.complete and older.complete)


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
        found = await _search_all(_Query(client, term, normalize_name(name)), today)
        if found is None:
            return failed
        records, since, partial = found
        cases, unclear, unclear_insolvencies = _matched_cases(records, since)
        overview = _overview(cases, records, today)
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
        overview=overview,
    )
