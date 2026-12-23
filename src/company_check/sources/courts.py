"""Court cases from portal.just.ro, which can be searched only by the name of a party."""

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import httpx
from defusedxml import ElementTree

from company_check.models import Fact, SourceResult
from company_check.sources.common import log_failure, request

SEARCH_URL = "http://portalquery.just.ro/query.asmx"
# There is no direct link to a case, so facts point to the public portal.
PORTAL_URL = "http://portal.just.ro"
_SOURCE = "courts"
_NAMESPACE = "portalquery.just.ro"
_TIMEOUT_SECONDS = 30
_YEARS = 3
# The most cases the service is believed to return for one search.
_CAP = 1000
_LISTED_CASES = 20

# What courts write after a party's name: its status, or who acts for it. Matched against normalized names.
_PARTY_SUFFIX = re.compile(
    r"((SOCIETATE )?IN (JUDICIAL )?(INSOLVENTA|FALIMENT|REORGANIZARE|LICHIDARE|PROCEDURA)|PRIN)\b"
)
# Matched against names as written, to build the search term.
_WRITTEN_PREFIX = re.compile(r"^\W*S\.?\s*C\b\.?", re.IGNORECASE)
_WRITTEN_FORM = re.compile(
    r"(^|[\s,]+)(S\.?\s?R\.?\s?L\.?(\s?-\s?D)?|S\.?\s?A\.?|S\.?N\.?C\.?|S\.?C\.?S\.?|S\.?C\.?A\.?|R\.?A\.?"
    r"|SOCIETATEA? CU R[AĂ]SPUNDERE LIMITAT[AĂ]|SOCIETATEA? PE AC[TŢȚ]IUNI)\s*$",
    re.IGNORECASE,
)
# Words of a party's name that a case subject may use without naming the party.
_COMMON_WORDS = frozenset(
    "SRL SOCIETATE SOCIETATEA COMERCIALA PRIN CUI ADMINISTRATOR JUDICIAR LICHIDATOR CREDITOR DEBITOR "
    "PROCEDURA INSOLVENTA INSOLVENTEI FALIMENT".split()
)

logger = logging.getLogger(__name__)


@dataclass
class _Case:
    number: str
    court: str
    day: date
    subject: str
    stage: str
    roles: list[str]
    insolvency: bool
    # Everyone's normalized name, only to check the subject. Never published.
    parties: set[str]

    @property
    def own_insolvency(self) -> bool:
        return self.insolvency and any("DEBITOR" in _fold(role) for role in self.roles)


def _today() -> date:
    return datetime.now(ZoneInfo("Europe/Bucharest")).date()


def _fold(text: str) -> str:
    """Uppercase without diacritics, whether written with a cedilla or a comma."""
    return "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char)).upper()


def normalize_name(name: str) -> str:
    """Reduce the spellings of one company's name to the same text."""
    text = " ".join(re.findall(r"[^\W_]+", _fold(name)))
    text = re.sub(r"\bSOCIETATEA? CU RASPUNDERE LIMITATA\b|\bS R L\b", "SRL", text)
    text = re.sub(r"\bSOCIETATEA? PE ACTIUNI\b|\bS A\b", "SA", text)
    return re.sub(r"^(S C|SC)\b ?", "", text)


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


def _soap_request(term: str) -> bytes:
    # No dates: the service takes minutes to answer a dated search, so old cases are dropped here.
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
        f'<CautareDosare xmlns="{_NAMESPACE}"><numeParte>{escape(term)}</numeParte>'
        '<institutie xsi:nil="true"/></CautareDosare></soap:Body></soap:Envelope>'
    ).encode()


def _text(element: Element, tag: str) -> str:
    return (element.findtext(f"{{{_NAMESPACE}}}{tag}") or "").strip()


def _dossiers(body: bytes) -> list[Element]:
    response = ElementTree.fromstring(body).find(f".//{{{_NAMESPACE}}}CautareDosareResponse")
    if response is None:
        raise ValueError("not an answer to the search")
    # With no matching case the response is empty, without even a result element.
    result = response.find(f"{{{_NAMESPACE}}}CautareDosareResult")
    if result is None:
        if len(response):
            raise ValueError("the answer has no result")
        return []
    return result.findall(f"{{{_NAMESPACE}}}Dosar")


def _safe_subject(subject: str, parties: set[str], company: str) -> str:
    """The subject, or nothing if it may name another party."""
    others = {word for party in parties for word in party.split() if len(word) > 2}
    others -= _COMMON_WORDS | set(company.split())
    return "" if others & set(normalize_name(subject).split()) else subject


def _matched_cases(dossiers: list[Element], company: str, since: date) -> list[_Case]:
    cases: dict[tuple[str, str], _Case] = {}
    for dossier in dossiers:
        number, court = _text(dossier, "numar"), _text(dossier, "institutie")
        day = date.fromisoformat(_text(dossier, "data")[:10])
        if not number or not court:
            raise ValueError("a case has no number or court")
        parties = set()
        roles = []
        for party in dossier.iter(f"{{{_NAMESPACE}}}DosarParte"):
            name = normalize_name(_text(party, "nume"))
            parties.add(name)
            if _is_company(name, company):
                roles.append(_text(party, "calitateParte"))
        if not roles or day < since:
            continue
        subject = _text(dossier, "obiect")
        about = _fold(f"{_text(dossier, 'categorieCazNume')} {subject}")
        case = cases.setdefault(
            (number, court),
            _Case(
                number=number,
                court=court,
                day=day,
                subject=subject,
                stage=_text(dossier, "stadiuProcesualNume"),
                roles=[],
                insolvency=False,
                parties=set(),
            ),
        )
        case.parties |= parties
        case.roles = list(dict.fromkeys([*case.roles, *filter(None, roles)]))
        case.insolvency |= "FALIMENT" in about or "INSOLVENT" in about
    for case in cases.values():
        case.subject = _safe_subject(case.subject, case.parties, company)
    # Own insolvency cases first, then the newest.
    return sorted(cases.values(), key=lambda case: (case.own_insolvency, case.day), reverse=True)


def _facts(cases: list[_Case], today: date) -> list[Fact]:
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

    facts = [fact("case_count", len(cases)), fact("own_insolvency_count", sum(case.own_insolvency for case in cases))]
    for number, case in enumerate(cases[:_LISTED_CASES], 1):
        values = {
            "case_number": case.number,
            "case_court": case.court,
            "case_date": case.day.isoformat(),
            "case_subject": case.subject,
            "case_stage": case.stage,
            "case_role": ", ".join(case.roles),
            "case_insolvency": ("own" if case.own_insolvency else "other") if case.insolvency else "",
        }
        facts += [fact(key, value, number) for key, value in values.items() if value]
    return facts


async def fetch_cases(client: httpx.AsyncClient, company_name: str) -> SourceResult:
    """Return the cases of the last three years that name the company as a party, matched by name."""
    today = _today()
    # 29 February has no counterpart in most years.
    since = today.replace(year=today.year - _YEARS, day=min(today.day, 28) if today.month == 2 else today.day)
    try:
        term = _search_term(company_name)
        if not term:
            raise ValueError("there is no name to search for")
        body = await request(
            client,
            "POST",
            SEARCH_URL,
            request_timeout=_TIMEOUT_SECONDS,
            content=_soap_request(term),
            headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{_NAMESPACE}/CautareDosare"'},
        )
        dossiers = _dossiers(body)
        cases = _matched_cases(dossiers, normalize_name(company_name), since)
    # SyntaxError is what the XML parser raises.
    except (httpx.HTTPError, ValueError, SyntaxError) as error:
        log_failure(logger, _SOURCE, error)
        return SourceResult(source=_SOURCE, status="failed", facts=[])
    return SourceResult(source=_SOURCE, status="ok", facts=_facts(cases, today), partial=len(dossiers) >= _CAP)
