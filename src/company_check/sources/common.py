"""What the sources share: requests with one retry, checked files to import and their cells, and failure logging."""

import asyncio
import io
import logging
import math
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import aclosing, asynccontextmanager, contextmanager
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import httpx
from pydantic import BaseModel

from company_check.logs import kind_of

_ATTEMPTS = 2
_MAX_REDIRECTS = 5

# Where the files to import are published.
DATA_GOV_RO = "data.gov.ro"
DATASET_URL = f"https://{DATA_GOV_RO}/dataset/"
DATASET_API_URL = f"https://{DATA_GOV_RO}/api/3/action/package_show"
FILE_TIMEOUT_SECONDS = 60
# The most that a check waits for a free service that is often busy.
LIVE_TIMEOUT_SECONDS = 20

_CHUNK_BYTES = 2**20
_MAX_BIGINT = 2**63 - 1

# How many of a company's contracts, tenders or projects are kept in a report, and the most of the name of a buyer.
NEWEST_KEPT = 10
BUYER_LIMIT = 300

logger = logging.getLogger(__name__)


class ImportFailedError(Exception):
    """A dataset could not be imported. The message is safe to log."""


class ImportRunningError(ImportFailedError):
    """There is another import of the same dataset, in this process or another."""


class Resource(BaseModel):
    id: str
    name: str
    url: str
    created: str
    last_modified: str | None = None

    @property
    def modified(self) -> str:
        """When the file was last changed, in a form that sorts by time."""
        return self.last_modified or self.created


class Organization(BaseModel):
    id: str


class _Dataset(BaseModel):
    resources: list[Resource]
    organization: Organization | None = None


class _Answer(BaseModel):
    result: _Dataset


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


def _took_too_long(error: httpx.HTTPError) -> bool:
    return isinstance(error, httpx.TimeoutException)


async def request_live(client: httpx.AsyncClient, method: str, url: str, **kwargs) -> bytes:
    """`request` with a limit for all of it, also for a server that sends a little now and then.

    A TimeoutError or httpx.TimeoutException is final: the whole check waits for the slowest source.
    """
    async with asyncio.timeout(LIVE_TIMEOUT_SECONDS):
        return await request(
            client, method, url, request_timeout=LIVE_TIMEOUT_SECONDS, give_up=_took_too_long, **kwargs
        )


async def fetch_resources(client: httpx.AsyncClient, dataset: str, publisher_id: str) -> list[Resource]:
    """The files of a dataset on data.gov.ro, or none if there is no such dataset of this publisher."""
    try:
        body = await request(
            client,
            "GET",
            DATASET_API_URL,
            request_timeout=FILE_TIMEOUT_SECONDS,
            params={"id": dataset},
            follow_redirects=False,
        )
    except httpx.HTTPStatusError as error:
        if error.response.status_code == httpx.codes.NOT_FOUND:
            return []
        raise
    found = _Answer.model_validate_json(body).result
    if not found.organization or found.organization.id != publisher_id:
        logger.warning("the dataset %s is of another publisher and is not used", dataset)
        return []
    return found.resources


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
    name = url.partition("?")[0].rpartition("/")[2]
    async with _open(client, url, host) as response:
        received = 0
        async for chunk in response.aiter_bytes():
            received += len(chunk)
            if max_bytes is not None and received > max_bytes:
                raise ImportFailedError(f"{name}: more than {max_bytes} bytes")
            yield chunk
        # A server that fails can end a file early as if it were complete. data.gov.ro gives the size only here.
        size = response.headers.get("content-range", "").rpartition("/")[2]
        if size.isdecimal() and received < int(size):
            raise httpx.RemoteProtocolError(f"{name}: {received} bytes of {size}")
        # Of what was sent, which can be packed.
        size = response.headers.get("content-length", "")
        if size.isdecimal() and response.num_bytes_downloaded < int(size):
            raise httpx.RemoteProtocolError(f"{name}: {response.num_bytes_downloaded} bytes of {size}")


async def download_all(client: httpx.AsyncClient, url: str, host: str, max_bytes: int) -> bytes:
    """A whole file from this host, for one that cannot be read in parts."""
    async with aclosing(download(client, url, host, max_bytes)) as chunks:
        return b"".join([chunk async for chunk in chunks])


def check_unpacked_size(content: bytes, what: str, max_bytes: int, max_members: int) -> None:
    """Refuse a file that is far larger than any so far, before the library unpacks it.

    The bytes are counted, because the sizes that a file states about itself can be false.
    """
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        members = archive.infolist()
        if len(members) > max_members:
            raise ImportFailedError(f"{what}: the file is too large: {len(members)} files in it")
        size = 0
        for member in members:
            # Python unpacks other kinds without a limit for each chunk, and no spreadsheet uses them.
            if member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise ImportFailedError(f"{what}: the file is packed in an unknown way")
            # Python stops at the stated size, so state more than is allowed.
            member.file_size = max_bytes + _CHUNK_BYTES
            with archive.open(member) as unpacked:
                while chunk := unpacked.read(_CHUNK_BYTES):
                    size += len(chunk)
                    if size > max_bytes:
                        raise ImportFailedError(f"{what}: the file is too large: more than {max_bytes} bytes unpacked")


@contextmanager
def reading_sheet(content: bytes, what: str, max_bytes: int, max_members: int) -> Iterator[None]:
    """Check the size of a spreadsheet, then turn whatever goes wrong while it is read into an ImportFailedError."""
    try:
        check_unpacked_size(content, what, max_bytes, max_members)
        yield
    except ImportFailedError:
        raise
    # A fault inside the library is not an Exception, and would stop the bot.
    except BaseException as error:
        raise ImportFailedError(f"{what}: the file cannot be read ({type(error).__name__})") from None


def cell_text(value: object) -> str:
    """The text of a cell. Where the sheet made a number or a date of it, as near as possible to what was written."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, date):
        value = f"{value:%d.%m.%Y}"
    text = str(value).strip()
    # Postgres text cannot hold a NUL character.
    if "\x00" in text:
        raise ValueError
    return text


def bigint(number: int) -> int:
    if not 0 <= number <= _MAX_BIGINT:
        raise ValueError
    return number


def whole_lei(value: object) -> int | None:
    """An amount in whole lei. None: the file does not give it."""
    if value == "":
        return None
    if not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError
    return bigint(int(Decimal(str(value)).to_integral_value(ROUND_HALF_UP)))


def may_be_temporary(error: httpx.HTTPError) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code == 429 or error.response.status_code >= 500
    return True


def log_failure(logger: logging.Logger, source: str, error: Exception) -> None:
    """Log only the kind of error: its message could quote the data."""
    logger.warning("%s fetch failed: %s", source, kind_of(error))
