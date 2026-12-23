"""What the sources share: requests with one retry, and failure logging."""

import logging
from collections.abc import Awaitable, Callable

import httpx

_ATTEMPTS = 2


async def request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    request_timeout: float,
    before_attempt: Callable[[], Awaitable[None]] | None = None,
    **kwargs,
) -> bytes:
    """Return the response body, retrying once if the failure may be temporary."""
    for attempt in range(1, _ATTEMPTS + 1):
        if before_attempt:
            await before_attempt()
        try:
            response = await client.request(method, url, timeout=request_timeout, **kwargs)
            response.raise_for_status()
            return response.content
        except httpx.TransportError:
            if attempt == _ATTEMPTS:
                raise
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if attempt == _ATTEMPTS or not (status == 429 or status >= 500):
                raise


def log_failure(logger: logging.Logger, source: str, error: Exception) -> None:
    """Log only the kind of error: its message could quote the data."""
    logger.warning("%s fetch failed: %s", source, type(error).__name__)
