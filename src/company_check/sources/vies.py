"""VIES, the VAT register of the European Union: whether a VAT number is valid for trade between its countries."""

import logging
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, StrictBool

from company_check.models import Fact, SourceResult
from company_check.sources.common import log_failure, request

VAT_URL = "https://ec.europa.eu/taxation_customs/vies/rest-api/ms/RO/vat"
_SOURCE = "vies"
_TIMEOUT_SECONDS = 15
# A busy service also says that the number is not valid, with another word here. Only these two are answers.
_ANSWERS = {"VALID": True, "INVALID": False}

logger = logging.getLogger(__name__)


class _Answer(BaseModel):
    """What is needed of the answer. It also has a name and an address, which are not kept."""

    isValid: StrictBool
    userError: str


async def fetch_vat(client: httpx.AsyncClient, cui: int) -> SourceResult:
    """Return whether the company's VAT number is valid in VIES as of today."""
    url = f"{VAT_URL}/{cui}"
    try:
        answer = _Answer.model_validate_json(await request(client, "GET", url, request_timeout=_TIMEOUT_SECONDS))
        if _ANSWERS.get(answer.userError) is not answer.isValid:
            raise ValueError("VIES did not say whether the number is valid")
    except (httpx.HTTPError, ValueError) as error:
        log_failure(logger, _SOURCE, error)
        return SourceResult(source=_SOURCE, status="failed", facts=[])

    now = datetime.now(UTC)
    today = now.astimezone(ZoneInfo("Europe/Bucharest")).date()
    fact = Fact(
        id=f"{_SOURCE}.valid",
        key="valid",
        value=answer.isValid,
        source=_SOURCE,
        source_url=url,
        retrieved_at=now,
        as_of=today,
    )
    return SourceResult(source=_SOURCE, status="ok", facts=[fact], url=url, retrieved_at=now, as_of=today)
