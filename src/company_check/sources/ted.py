"""TED, the journal of public tenders of the European Union: the award notices that name a company as a winner."""

import logging
import re
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field

from company_check.models import Award, Awards, SourceResult
from company_check.sources.common import BUYER_LIMIT, NEWEST_AWARDS, log_failure, request
from company_check.texts import fold, printable

SEARCH_URL = "https://api.ted.europa.eu/v3/notices/search"
SITE_URL = "https://ted.europa.eu"
NOTICE_URL = f"{SITE_URL}/en/notice/-/detail/"
_SOURCE = "tenders"
_TIMEOUT_SECONDS = 20
# The most that TED gives in one answer.
_LIMIT = 250
_FIELDS = ["publication-number", "publication-date", "buyer-name", "winner-identifier", "winner-country"]
_ROMANIA = "ROU"
# A number without letters before it, or with those of Romania.
_MAY_BE_ROMANIAN = re.compile(r"\s*(?:RO?)?[^A-Z0-9]*[0-9]", re.IGNORECASE)

logger = logging.getLogger(__name__)


class _Notice(BaseModel):
    number: str = Field(alias="publication-number", pattern=r"^[0-9]{1,9}-[0-9]{4}$")
    # Such as "2026-10-30+01:00" or "2023-12-12Z".
    published: str = Field(alias="publication-date", pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}")
    # Lists of names by language. One in another form must not cost the whole answer.
    buyers: Any = Field(None, alias="buyer-name")
    # One entry for each winner, usually in the same order, but a winner can lack one of the two.
    identifiers: list[str] = Field([], alias="winner-identifier")
    countries: list[str] = Field([], alias="winner-country")


class _Answer(BaseModel):
    notices: list[_Notice]
    totalNoticeCount: int
    timedOut: bool = False


def _is_company(notice: _Notice, cui: int) -> bool:
    """Whether the number that was found can be the company's. No: it clearly belongs to a winner from elsewhere."""
    places = [place for place, written in enumerate(notice.identifiers) if re.sub(r"[^0-9]", "", written) == str(cui)]
    if not places:
        return True
    if len(notice.identifiers) == len(notice.countries):
        return any(notice.countries[place] == _ROMANIA for place in places)
    return any(_MAY_BE_ROMANIAN.match(notice.identifiers[place]) for place in places)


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
        answer = _Answer.model_validate_json(
            await request(client, "POST", SEARCH_URL, request_timeout=_TIMEOUT_SECONDS, json=body)
        )
        if not answer.notices and (answer.totalNoticeCount or answer.timedOut):
            raise ValueError("TED did not give the notices it found")
        found = [_award(notice) for notice in answer.notices if _is_company(notice, cui)]
    except (httpx.HTTPError, ValueError) as error:
        log_failure(logger, _SOURCE, error)
        return SourceResult(source=_SOURCE, status="failed", facts=[])

    # The number of all notices would include those of other companies, so it is not used as a count.
    more = answer.timedOut or answer.totalNoticeCount > len(answer.notices)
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
            buyers=len({fold(award.buyer) for award in found if award.buyer}),
            newest=sorted(found, key=lambda award: award.signed, reverse=True)[:NEWEST_AWARDS],
            since="",
            more=more,
        ),
    )
