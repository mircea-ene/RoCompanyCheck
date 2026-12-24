"""ANAF, the Romanian tax authority: company and VAT status, and yearly balance sheets."""

import asyncio
import logging
import time
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field, StrictBool

from company_check.models import Company, Fact, SourceResult
from company_check.sources.common import log_failure, request

COMPANY_URL = "https://webservicesp.anaf.ro/api/PlatitorTvaRest/v9/tva"
BALANCE_URL = "https://webservicesp.anaf.ro/bilant"
_COMPANY_SOURCE = "anaf_company"
_FINANCIALS_SOURCE = "anaf_financials"
_TIMEOUT_SECONDS = 15

# The rows of the standard balance sheet form, in order, with labels reduced by _normalize. Other forms
# (insurers, banks) reuse some of these labels for different figures, so only this form is read.
_STANDARD_FORM = (
    "activeimobilizatetotal",
    "activecirculantetotaldincare",
    "stocuri",
    "creante",
    "casasiconturilabanci",
    "cheltuieliinavans",
    "datorii",
    "venituriinavans",
    "provizioane",
    "capitaluritotaldincare",
    "capitalsubscrisvarsat",
    "patrimoniulregiei",
    "cifradeafacerineta",
    "venituritotale",
    "cheltuielitotale",
    "profitbrut",
    "pierderebruta",
    "profitnet",
    "pierdereneta",
    "numarmediudesalariati",
)
_CODES = tuple(f"I{number}" for number in range(1, len(_STANDARD_FORM) + 1))
# The rows that are published.
_INDICATORS = {
    "cifradeafacerineta": "net_revenue",
    "profitnet": "net_profit",
    "pierdereneta": "net_loss",
    "capitaluritotaldincare": "total_equity",
    "datorii": "total_debt",
    "numarmediudesalariati": "employees",
    "activeimobilizatetotal": "fixed_assets",
    "activecirculantetotaldincare": "current_assets",
    "stocuri": "inventories",
    "creante": "receivables",
    "casasiconturilabanci": "cash",
    "venituritotale": "total_income",
    "cheltuielitotale": "total_expenses",
}

logger = logging.getLogger(__name__)


class UnsupportedFormError(ValueError):
    """The balance sheet does not have the rows of the standard form."""


class RateLimiter:
    """Lets callers through one at a time, at least `interval` seconds apart."""

    def __init__(
        self,
        interval: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._interval = interval
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._last = float("-inf")

    async def wait(self) -> None:
        async with self._lock:
            # A loop, because a sleep can end slightly early.
            while (delay := self._last + self._interval - self._clock()) > 0:
                await self._sleep(delay)
            self._last = self._clock()


# ANAF allows one request per second, so both services and all callers share this.
_limiter = RateLimiter()


class _General(BaseModel):
    cui: int
    denumire: str = Field(min_length=1)
    adresa: str
    nrRegCom: str
    stare_inregistrare: str
    data_inregistrare: str
    forma_juridica: str
    forma_organizare: str
    cod_CAEN: str
    # The parts that are `Any` may be missing or have another form: that must not cost the whole check.
    statusRO_e_Factura: Any = None


class _Vat(BaseModel):
    scpTVA: StrictBool
    perioade_TVA: Any = None


class _Inactive(BaseModel):
    statusInactivi: StrictBool
    dataInactivare: str
    dataRadiere: str
    dataReactivare: Any = None


class _Found(BaseModel):
    date_generale: _General
    inregistrare_scop_Tva: _Vat
    stare_inactiv: _Inactive
    inregistrare_RTVAI: Any = None
    inregistrare_SplitTVA: Any = None


class _CompanyAnswer(BaseModel):
    found: list[_Found]
    notFound: list[int]


class _Indicator(BaseModel):
    # The row's code in the form, such as "I1".
    indicator: str = ""
    # Some rows of the insurers' form have no label.
    val_den_indicator: str = ""
    val_indicator: int


class _BalanceSheet(BaseModel):
    an: int
    cui: int
    i: list[_Indicator]


async def _request(client: httpx.AsyncClient, method: str, url: str, **kwargs) -> bytes:
    return await request(client, method, url, request_timeout=_TIMEOUT_SECONDS, before_attempt=_limiter.wait, **kwargs)


def _fact(source: str, key: str, value: str | int | bool, url: str, as_of: date, year: int | None = None) -> Fact:
    fact_id = f"{source}.{key}" if year is None else f"{source}.{key}.{year}"
    return Fact(
        id=fact_id, key=key, value=value, source=source, source_url=url, retrieved_at=datetime.now(UTC), as_of=as_of
    )


def _yes_or_no(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _part(block: Any, key: str) -> Any:
    return block.get(key) if isinstance(block, dict) else None


def _iso_date(value: Any) -> str | None:
    """The date as ANAF writes it, or None if it is not one."""
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except (AttributeError, ValueError):
        return None


def _is_current(period: Any) -> bool:
    """Whether ANAF gives this period as a VAT payer without an end: None or blank, but not left out."""
    if not isinstance(period, dict) or "data_sfarsit_ScpTVA" not in period:
        return False
    end = period["data_sfarsit_ScpTVA"]
    return end is None or (isinstance(end, str) and not end.strip())


def _vat_since(vat: _Vat, today: date) -> str | None:
    """When the current period as a VAT payer began. None: it is no payer, or ANAF does not say."""
    if not vat.scpTVA or not isinstance(vat.perioade_TVA, list):
        return None
    current = [_iso_date(_part(period, "data_inceput_ScpTVA")) for period in vat.perioade_TVA if _is_current(period)]
    return max((start for start in current if start and start <= today.isoformat()), default=None)


def _is_unknown(body: bytes, cui: int) -> bool:
    answer = _CompanyAnswer.model_validate_json(body)
    return not answer.found and cui in answer.notFound


def _company_result(status: Literal["ok", "not_found"], facts: list[Fact], today: date) -> SourceResult:
    return SourceResult(
        source=_COMPANY_SOURCE,
        status=status,
        facts=facts,
        url=COMPANY_URL,
        retrieved_at=datetime.now(UTC),
        as_of=today,
    )


async def fetch_company(client: httpx.AsyncClient, cui: int) -> tuple[Company | None, SourceResult]:
    """Return the company's identity and tax status as of today."""
    today = datetime.now(ZoneInfo("Europe/Bucharest")).date()
    try:
        try:
            body = await _request(client, "POST", COMPANY_URL, json=[{"cui": cui, "data": today.isoformat()}])
        except httpx.HTTPStatusError as error:
            # ANAF answers an unknown CUI with 404 and an ordinary answer body.
            if error.response.status_code != 404 or not _is_unknown(error.response.content, cui):
                raise
            return None, _company_result("not_found", [], today)
        answer = _CompanyAnswer.model_validate_json(body)
        if len(answer.found) != 1 or answer.found[0].date_generale.cui != cui:
            raise ValueError("the answer is not about the requested company")
    except (httpx.HTTPError, ValueError) as error:
        log_failure(logger, _COMPANY_SOURCE, error)
        return None, SourceResult(source=_COMPANY_SOURCE, status="failed", facts=[])

    found = answer.found[0]
    general, inactive = found.date_generale, found.stare_inactiv
    values = {
        "name": general.denumire,
        "registration_number": general.nrRegCom,
        "registration_status": general.stare_inregistrare,
        "registration_date": general.data_inregistrare,
        "legal_form": general.forma_juridica,
        "vat_payer": found.inregistrare_scop_Tva.scpTVA,
        "vat_since": _vat_since(found.inregistrare_scop_Tva, today),
        "vat_cash": _yes_or_no(_part(found.inregistrare_RTVAI, "statusTvaIncasare")),
        "vat_split": _yes_or_no(_part(found.inregistrare_SplitTVA, "statusSplitTVA")),
        "e_invoice": _yes_or_no(general.statusRO_e_Factura),
        "inactive": inactive.statusInactivi,
        # The date may outlive the inactivity, as after a reactivation.
        "inactive_since": inactive.dataInactivare if inactive.statusInactivi else "",
        "reactivated_on": _iso_date(inactive.dataReactivare),
        "deregistered_on": inactive.dataRadiere,
        "address": general.adresa,
        "caen_code": general.cod_CAEN,
    }
    company = Company(
        cui=cui,
        name=general.denumire.strip(),
        reg_no=general.nrRegCom.strip(),
        is_legal_entity=general.forma_organizare.strip().upper() == "PERSOANA JURIDICA",
    )
    facts = []
    for key, value in values.items():
        if isinstance(value, str):
            value = value.strip()
        if value is not None and value != "":
            facts.append(_fact(_COMPANY_SOURCE, key, value, COMPANY_URL, today))
    return company, _company_result("ok", facts, today)


def _normalize(label: str) -> str:
    """Keep only unaccented lowercase letters and digits."""
    return "".join(char for char in unicodedata.normalize("NFKD", label).casefold() if char.isalnum())


def _year_facts(sheet: _BalanceSheet, url: str) -> list[Fact]:
    if not sheet.i:
        return []
    # ANAF does not always send the rows in the order of the form, but their codes give it.
    by_code = {row.indicator: row for row in sheet.i}
    if len(by_code) != len(sheet.i) or by_code.keys() != set(_CODES):
        raise UnsupportedFormError
    rows: list[tuple[str, int]] = []
    for indicator in (by_code[code] for code in _CODES):
        label = _normalize(indicator.val_den_indicator)
        # The net loss, after the net profit, is sometimes mislabelled "Pierdere bruta".
        if label == "pierderebruta" and any(seen == "profitnet" for seen, _ in rows):
            label = "pierdereneta"
        if label in _STANDARD_FORM:
            rows.append((label, indicator.val_indicator))
    if tuple(label for label, _ in rows) != _STANDARD_FORM:
        raise UnsupportedFormError
    values = {_INDICATORS[label]: value for label, value in rows if label in _INDICATORS}
    as_of = date(sheet.an, 12, 31)
    return [_fact(_FINANCIALS_SOURCE, key, value, url, as_of, sheet.an) for key, value in values.items()]


async def fetch_financials(client: httpx.AsyncClient, cui: int, years: list[int]) -> SourceResult:
    """Return the main balance sheet figures for each of `years` that has them."""
    facts: list[Fact] = []
    failures = 0
    answered = None
    for year in years:
        url = str(httpx.URL(BALANCE_URL, params={"an": year, "cui": cui}))
        try:
            sheet = _BalanceSheet.model_validate_json(await _request(client, "GET", url))
            if (sheet.an, sheet.cui) != (year, cui):
                raise ValueError("the answer is not the requested balance sheet")
            facts += _year_facts(sheet, url)
            answered = url
        except (httpx.HTTPError, ValueError) as error:
            log_failure(logger, _FINANCIALS_SOURCE, error)
            failures += 1

    # Without a single figure, a year that failed could be the one that has them.
    if failures and not facts:
        return SourceResult(source=_FINANCIALS_SOURCE, status="failed", facts=[])
    return SourceResult(
        source=_FINANCIALS_SOURCE,
        status="ok" if facts else "not_found",
        facts=facts,
        partial=failures > 0,
        url=answered,
        retrieved_at=datetime.now(UTC),
    )
