"""TED, the journal of public tenders of the European Union: the award notices that name a company as a winner."""

import logging
import re
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field

from company_check.models import Award, Awards, SourceResult
from company_check.sources.common import BUYER_LIMIT, NEWEST_AWARDS, log_failure, request_live
from company_check.texts import fold, printable

SEARCH_URL = "https://api.ted.europa.eu/v3/notices/search"
SITE_URL = "https://ted.europa.eu"
NOTICE_URL = f"{SITE_URL}/en/notice/-/detail/"
_SOURCE = "tenders"
# The most that TED gives in one answer.
_LIMIT = 250
_FIELDS = ["publication-number", "publication-date", "buyer-name", "winner-identifier", "winner-country"]
_ROMANIA = "ROU"
# A whole identifier: a number, perhaps with letters that name a country before it.
_NUMBER = re.compile(r"\s*([A-Z]{0,2})[\s.:-]*([0-9]+)[\s.,;]*", re.IGNORECASE)
_ROMANIAN_PREFIXES = ("RO", "R")
# Those of VAT numbers of other countries. Other letters, such as NR, do not say where a company is from.
_FOREIGN_PREFIXES = frozenset(
    "AT BE BG CH CY CZ DE DK EE EL ES FI FR GB GR HR HU IE IT LT LU LV MT NL NO PL PT SE SI SK XI".split()
)

logger = logging.getLogger(__name__)


class _Notice(BaseModel):
    number: str = Field(alias="publication-number", pattern=r"^[0-9]{1,9}-[0-9]{4}$")
    # Such as "2026-10-30+01:00" or "2023-12-12Z".
    published: str = Field(alias="publication-date", pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}")
    # Lists of names by language. One in another form must not cost the whole answer.
    buyers: Any = Field(None, alias="buyer-name")
    # One entry for each winner, usually in the same order, but a winner can lack one of the two.
    identifiers: list[str | None] | None = Field(None, alias="winner-identifier")
    countries: list[str | None] | None = Field(None, alias="winner-country")


class _Answer(BaseModel):
    notices: list[_Notice]
    totalNoticeCount: int
    timedOut: bool = False


def _is_company(notice: _Notice, cui: int) -> bool | None:
    """Whether the company is a winner in this notice. None: it cannot be told.

    The search does not tell: the number and the country it asks for can be those of two winners of one notice.
    """
    identifiers, countries = notice.identifiers, notice.countries
    if identifiers is None or countries is None or None in identifiers or None in countries:
        return None
    # Whose country is whose is only known if there is one for each winner.
    paired = len(identifiers) == len(countries)
    only_romanian = bool(countries) and set(countries) == {_ROMANIA}
    foreign = []
    for place, written in enumerate(identifiers):
        if not re.search(rf"(?<![0-9]){cui}(?![0-9])", written):
            continue
        whole = _NUMBER.fullmatch(written)
        prefix = whole[1].upper() if whole else ""
        if paired and countries[place] != _ROMANIA:
            # A Romanian number beside another country: one of the two is wrong.
            foreign.append(prefix not in _ROMANIAN_PREFIXES)
        elif whole and (prefix in _ROMANIAN_PREFIXES or (not prefix and (paired or only_romanian))):
            return True
        else:
            foreign.append(not paired and prefix in _FOREIGN_PREFIXES)
    return False if foreign and all(foreign) else None


def _buyer(names: Any) -> str:
    """Who awarded the contracts, in Romanian if the notice has that. Empty: it does not say."""
    if not isinstance(names, dict) or not names:
        return ""
    found = names.get("ron") or names.get("eng") or next(iter(names.values()))
    found = found if isinstance(found, list) else [found]
    parts = dict.fromkeys(printable(name).strip() for name in found if isinstance(name, str))
    return ", ".join(filter(None, parts))[:BUYER_LIMIT]


def _award(notice: _Notice) -> Award:
    # The values in a notice are for all its winners together, so none is given as the company's.
    published = date.fromisoformat(notice.published[:10])
    return Award(_buyer(notice.buyers), published, None, "", "notice", f"{NOTICE_URL}{notice.number}")


async def fetch_tenders(client: httpx.AsyncClient, cui: int) -> SourceResult:
    """Return how many award notices name the company as a winner, and the newest of them."""
    query = (
        f'winner-identifier IN ({cui} RO{cui} "RO {cui}") AND winner-country={_ROMANIA} SORT BY publication-date DESC'
    )
    body = {"query": query, "fields": _FIELDS, "limit": _LIMIT, "page": 1}
    try:
        answer = _Answer.model_validate_json(await request_live(client, "POST", SEARCH_URL, json=body))
        if not answer.notices and (answer.totalNoticeCount or answer.timedOut):
            raise ValueError("TED did not give the notices it found")
        certain = [_is_company(notice, cui) for notice in answer.notices]
        found = [_award(notice) for notice, own in zip(answer.notices, certain, strict=True) if own]
    except (httpx.HTTPError, TimeoutError, ValueError) as error:
        log_failure(logger, _SOURCE, error)
        return SourceResult(source=_SOURCE, status="failed", facts=[])

    # The number of all notices would include those of other companies, so it is not used as a count.
    unmatched = certain.count(None)
    more = answer.timedOut or answer.totalNoticeCount > len(answer.notices) or unmatched > 0
    now = datetime.now(UTC)
    return SourceResult(
        source=_SOURCE,
        status="ok" if found else "not_found",
        facts=[],
        partial=answer.timedOut or (more and not found),
        url=SITE_URL,
        retrieved_at=now,
        as_of=now.astimezone(ZoneInfo("Europe/Bucharest")).date(),
        awards=Awards(
            contracts=len(found),
            frameworks=0,
            call_offs=0,
            # Not shown: one buyer can be written in several ways.
            buyers=len({fold(award.buyer) for award in found if award.buyer}),
            newest=sorted(found, key=lambda award: award.signed, reverse=True)[:NEWEST_AWARDS],
            since="",
            more=more,
            unmatched=unmatched,
        ),
    )
