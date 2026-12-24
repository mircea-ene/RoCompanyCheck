"""What the sources share: requests with one retry, and failure logging."""

import logging
from collections.abc import Awaitable, Callable

import httpx

from company_check.logs import kind_of

_ATTEMPTS = 2


async def request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    request_timeout: float,
    before_attempt: Callable[[], Awaitable[None]] | None = None,
    give_up: Callable[[httpx.HTTPError], bool] | None = None,
    **kwargs,
) -> bytes:
    """Return the response body, retrying once if the failure may be temporary and `give_up` does not say no."""
    for attempt in range(1, _ATTEMPTS + 1):
        if before_attempt:
            await before_attempt()
        try:
            response = await client.request(method, url, timeout=request_timeout, **kwargs)
            response.raise_for_status()
            return response.content
        except (httpx.TransportError, httpx.HTTPStatusError) as error:
            if attempt == _ATTEMPTS or not _may_be_temporary(error) or (give_up and give_up(error)):
                raise


def _may_be_temporary(error: httpx.HTTPError) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code == 429 or error.response.status_code >= 500
    return True


def log_failure(logger: logging.Logger, source: str, error: Exception) -> None:
    """Log only the kind of error: its message could quote the data."""
    logger.warning("%s fetch failed: %s", source, kind_of(error))
