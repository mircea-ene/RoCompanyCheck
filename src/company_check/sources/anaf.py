"""ANAF, the Romanian tax authority: company and VAT status, and yearly balance sheets."""

import asyncio
import logging
import time
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field, StrictBool

from company_check.models import Company, Fact, SourceResult

COMPANY_URL = "https://webservicesp.anaf.ro/api/PlatitorTvaRest/v9/tva"
BALANCE_URL = "https://webservicesp.anaf.ro/bilant"
_COMPANY_SOURCE = "anaf_company"
_FINANCIALS_SOURCE = "anaf_financials"
_TIMEOUT_SECONDS = 15
_ATTEMPTS = 2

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
# The rows that are published.
_INDICATORS = {
    "cifradeafacerineta": "net_revenue",
    "profitnet": "net_profit",
    "pierdereneta": "net_loss",
    "capitaluritotaldincare": "total_equity",
    "datorii": "total_debt",
    "numarmediudesalariati": "employees",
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


class _Vat(BaseModel):
    scpTVA: StrictBool


class _Inactive(BaseModel):
    statusInactivi: StrictBool
    dataInactivare: str
    dataRadiere: str


class _Found(BaseModel):
    date_generale: _General
    inregistrare_scop_Tva: _Vat
    stare_inactiv: _Inactive


class _CompanyAnswer(BaseModel):
    found: list[_Found]
    notFound: list[int]


class _Indicator(BaseModel):
    # Some rows of the insurers' form have no label.
    val_den_indicator: str = ""
    val_indicator: int


class _BalanceSheet(BaseModel):
    an: int
    cui: int
    i: list[_Indicator]


async def _request(client: httpx.AsyncClient, method: str, url: str, **kwargs) -> bytes:
    """Return the response body, retrying once if the failure may be temporary."""
    for attempt in range(1, _ATTEMPTS + 1):
        await _limiter.wait()
        try:
            response = await client.request(method, url, timeout=_TIMEOUT_SECONDS, **kwargs)
            response.raise_for_status()
            return response.content
        except httpx.TransportError:
            if attempt == _ATTEMPTS:
                raise
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if attempt == _ATTEMPTS or not (status == 429 or status >= 500):
                raise


def _fact(source: str, key: str, value: str | int | bool, url: str, as_of: date, year: int | None = None) -> Fact:
    fact_id = f"{source}.{key}" if year is None else f"{source}.{key}.{year}"
    return Fact(
        id=fact_id, key=key, value=value, source=source, source_url=url, retrieved_at=datetime.now(UTC), as_of=as_of
    )


def _log_failure(source: str, error: Exception) -> None:
    logger.warning("%s fetch failed: %s", source, type(error).__name__)


def _is_unknown(body: bytes, cui: int) -> bool:
    answer = _CompanyAnswer.model_validate_json(body)
    return not answer.found and cui in answer.notFound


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
            return None, SourceResult(source=_COMPANY_SOURCE, status="not_found", facts=[])
        answer = _CompanyAnswer.model_validate_json(body)
        if len(answer.found) != 1 or answer.found[0].date_generale.cui != cui:
            raise ValueError("the answer is not about the requested company")
    except (httpx.HTTPError, ValueError) as error:
        _log_failure(_COMPANY_SOURCE, error)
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
        "inactive": inactive.statusInactivi,
        # The date may outlive the inactivity, as after a reactivation.
        "inactive_since": inactive.dataInactivare if inactive.statusInactivi else "",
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
        if value != "":
            facts.append(_fact(_COMPANY_SOURCE, key, value, COMPANY_URL, today))
    return company, SourceResult(source=_COMPANY_SOURCE, status="ok", facts=facts)


def _normalize(label: str) -> str:
    """Keep only unaccented lowercase letters and digits."""
    return "".join(char for char in unicodedata.normalize("NFKD", label).casefold() if char.isalnum())


def _year_facts(sheet: _BalanceSheet, url: str) -> list[Fact]:
    if not sheet.i:
        return []
    rows: list[tuple[str, int]] = []
    for indicator in sheet.i:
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
    for year in years:
        url = str(httpx.URL(BALANCE_URL, params={"an": year, "cui": cui}))
        try:
            sheet = _BalanceSheet.model_validate_json(await _request(client, "GET", url))
            if (sheet.an, sheet.cui) != (year, cui):
                raise ValueError("the answer is not the requested balance sheet")
            facts += _year_facts(sheet, url)
        except (httpx.HTTPError, ValueError) as error:
            _log_failure(_FINANCIALS_SOURCE, error)
            failures += 1

    if years and failures == len(years):
        return SourceResult(source=_FINANCIALS_SOURCE, status="failed", facts=[])
    if not facts and not failures:
        return SourceResult(source=_FINANCIALS_SOURCE, status="not_found", facts=[])
    return SourceResult(source=_FINANCIALS_SOURCE, status="ok", facts=facts, partial=failures > 0)
