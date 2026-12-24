"""What the sources share: requests with one retry, checked downloads of files to import, and failure logging."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import httpx

from company_check.logs import kind_of

_ATTEMPTS = 2
_MAX_REDIRECTS = 5

# Where the files to import are published.
DATA_GOV_RO = "data.gov.ro"
DATASET_URL = f"https://{DATA_GOV_RO}/dataset/"
FILE_TIMEOUT_SECONDS = 60

# How many of the contracts that a company won are kept in a report, and the most of the name of a buyer.
NEWEST_AWARDS = 10
BUYER_LIMIT = 300


class ImportFailedError(Exception):
    """A dataset could not be imported. The message is safe to log."""


class ImportRunningError(ImportFailedError):
    """There is another import of the same dataset, in this process or another."""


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
            if attempt == _ATTEMPTS or not may_be_temporary(error) or (give_up and give_up(error)):
                raise


def _checked(url: httpx.URL, host: str) -> httpx.URL:
    if url.scheme != "https" or url.host != host:
        raise ImportFailedError(f"{url.host or 'a download link'} is not an HTTPS address on {host}")
    return url


@asynccontextmanager
async def _open(client: httpx.AsyncClient, url: str, host: str) -> AsyncIterator[httpx.Response]:
    """Open a streamed download, checking every redirect before following it."""
    target = _checked(httpx.URL(url), host)
    for _ in range(_MAX_REDIRECTS + 1):
        async with client.stream("GET", target, timeout=FILE_TIMEOUT_SECONDS, follow_redirects=False) as response:
            if not response.has_redirect_location:
                response.raise_for_status()
                yield response
                return
            target = _checked(target.join(response.headers["location"]), host)
    raise ImportFailedError("too many redirects")


async def download(
    client: httpx.AsyncClient, url: str, host: str, max_bytes: int | None = None
) -> AsyncIterator[bytes]:
    """Yield a file from this host as it downloads. One that is cut short, or larger than `max_bytes`, is an error."""
    async with _open(client, url, host) as response:
        received = 0
        async for chunk in response.aiter_bytes():
            received += len(chunk)
            if max_bytes is not None and received > max_bytes:
                raise ImportFailedError(f"{url.rpartition('/')[2]}: more than {max_bytes} bytes")
            yield chunk
        # A server that fails can end a file early as if it were complete. data.gov.ro gives the size only here.
        size = response.headers.get("content-range", "").rpartition("/")[2]
        if size.isdecimal() and received < int(size):
            raise httpx.RemoteProtocolError(f"{url.rpartition('/')[2]}: {received} bytes of {size}")


def may_be_temporary(error: httpx.HTTPError) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code == 429 or error.response.status_code >= 500
    return True


def log_failure(logger: logging.Logger, source: str, error: Exception) -> None:
    """Log only the kind of error: its message could quote the data."""
    logger.warning("%s fetch failed: %s", source, kind_of(error))
