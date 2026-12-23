import asyncio
import logging
from datetime import date

import httpx
import pytest

from company_check.sources import onrc

FIRMS_TITLE = "Firme înregistrate la Registrul Comerțului până la data de "
CODES_TITLE = (
    "Nomenclatoare utilizate în decodificarea stării firmei, a obiectului de activitate și a versiunii CAEN - "
)
FILES = "https://data.gov.ro/dataset/x/resource/y/download/"

FIRMS_HEADER = "DENUMIRE^CUI^COD_INMATRICULARE^DATA_INMATRICULARE^FORMA_JURIDICA"
STATUS_HEADER = "COD_INMATRICULARE^COD"
NAMES_HEADER = "COD^DENUMIRE"


def firm(cui, reg_no, form="SRL", name="ALFA SRL") -> str:
    return f"{name}^{cui}^{reg_no}^01/01/2000^{form}"


FIRMS = [
    firm(1590082, "J40/1/2000", "SA", "S.C. \"OMV\" 'PETROM' SA"),
    firm(222, "J40/2/2000", name='"ROMÂNA'),
    firm(333, "J40/3/2000"),
    firm(0, "J40/4/2000"),
    firm("", "J40/5/2000"),
    firm(601, "J40/601/2000", "PF"),
    firm(602, "J40/602/2000", "II"),
    firm(603, "J40/603/2000", "IF"),
    firm(604, "J40/604/2000", "PFA"),
    firm(605, "J40/605/2000", "AF"),
    # A registration code starting with F is a natural person's, whatever the form says.
    firm(606, "F40/6/2000", "SRL"),
    firm(607, "F2023000607001", ""),
    firm(608, " f40/8/2000", "N/A"),
]
STATUSES = ["J40/1/2000^1107", "J40/1/2000^1048", "J40/1/2000^1048", "J40/2/2000^9999", "F40/6/2000^1048"]
NAMES = ["1048^funcțiune", "1107^insolvență"]


def csv(header: str, rows: list[str]) -> bytes:
    """A file as ONRC publishes it: UTF-8 with BOM, CRLF line ends."""
    return ("﻿" + "".join(f"{line}\r\n" for line in [header, *rows])).encode()


ONRC = {"id": "16c83dbe-5a2b-466b-abda-7722354b665c", "name": "onrc"}
OTHER = {"id": "00000000-0000-0000-0000-000000000000", "name": "onrc"}
TODAY = date(2027, 2, 1)


def dataset(name: str, title: str, files: list[str], base: str = FILES, organization: dict | None = ONRC) -> dict:
    resources = [{"name": f.upper(), "url": base + f} for f in files]
    return {"name": name, "title": title, "resources": resources, "organization": organization}


class Portal:
    """A fake data.gov.ro. Records the requested URLs."""

    def __init__(self, day="03.12.2026", firms=FIRMS, statuses=STATUSES, names=NAMES) -> None:
        self.day = day
        self.files = {
            "od_firme.csv": csv(FIRMS_HEADER, firms),
            "od_stare_firma.csv": csv(STATUS_HEADER, statuses),
            "n_stare_firma.csv": csv(NAMES_HEADER, names),
        }
        self.datasets = [
            dataset("alte", f"Firme radiate de la Registrul Comerțului {day}", ["od_firme.csv"]),
            # Older, but listed first.
            dataset("firme-old", FIRMS_TITLE + "04.11.2026", ["od_firme.csv"], "https://data.gov.ro/old/"),
            dataset("firme-new", FIRMS_TITLE + day, ["od_firme.csv", "od_stare_firma.csv"]),
            dataset("coduri", CODES_TITLE + day, ["n_stare_firma.csv"]),
        ]
        self.requested: list[str] = []
        self.searches: list[httpx.QueryParams] = []
        self.redirects: dict[str, str] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requested.append(url)
        if request.url.path == "/api/3/action/package_search":
            self.searches.append(request.url.params)
            return httpx.Response(200, json={"success": True, "result": {"results": self.datasets}})
        name = url.rsplit("/", 1)[-1]
        if url in self.redirects:
            return httpx.Response(302, headers={"Location": self.redirects[url]})
        content = self.files[name]
        return httpx.Response(200, content=content if not isinstance(content, bytes) else in_pieces(content))

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self), follow_redirects=True)


async def in_pieces(content: bytes):
    """Small pieces, so that lines and characters are split between them."""
    for start in range(0, len(content), 7):
        yield content[start : start + 7]


async def run(pool, portal: Portal, **kwargs) -> date:
    async with portal.client() as client:
        return await onrc.import_latest(pool, client, **{"today": TODAY} | kwargs)


async def stored(pool) -> list[tuple]:
    rows = await pool.fetch("SELECT cui, reg_no, status_code FROM onrc_company ORDER BY cui, status_code")
    return [tuple(row) for row in rows]


def values(result) -> list[tuple]:
    return [(fact.id, fact.value) for fact in result.facts]


async def test_imports_the_newest_dataset_and_keeps_only_legal_entities(pool):
    assert await run(pool, Portal()) == date(2026, 12, 3)

    assert await stored(pool) == [
        (222, "J40/2/2000", 9999),
        (333, "J40/3/2000", None),
        (1590082, "J40/1/2000", 1048),
        (1590082, "J40/1/2000", 1107),
    ]


async def test_returns_every_status_of_a_company_ordered_by_code(pool):
    await run(pool, Portal())

    result = await onrc.fetch_status(pool, 1590082)

    assert (result.source, result.status, result.partial) == ("registry", "ok", False)
    assert values(result) == [
        ("registry.status_code.1", 1048),
        ("registry.status.1", "funcțiune"),
        ("registry.status_code.2", 1107),
        ("registry.status.2", "insolvență"),
    ]
    fact = result.facts[0]
    assert (fact.key, fact.source, fact.as_of) == ("status_code", "registry", date(2026, 12, 3))
    assert fact.source_url == "https://data.gov.ro/dataset/firme-new"
    assert fact.retrieved_at.tzinfo is not None


async def test_a_code_missing_from_the_list_keeps_the_code(pool):
    await run(pool, Portal())

    result = await onrc.fetch_status(pool, 222)

    assert values(result) == [("registry.status_code.1", 9999), ("registry.status.1", "cod necunoscut")]


async def test_a_company_without_statuses_and_an_unknown_one(pool):
    await run(pool, Portal())

    known = await onrc.fetch_status(pool, 333)
    unknown = await onrc.fetch_status(pool, 606)

    assert (known.status, known.facts) == ("ok", [])
    assert (unknown.status, unknown.facts) == ("not_found", [])
    for result in (known, unknown):
        assert result.url.startswith(onrc.DATASET_URL)
        assert result.as_of == date(2026, 12, 3)
        assert result.retrieved_at is not None


async def test_status_is_failed_before_any_import(pool):
    assert (await onrc.fetch_status(pool, 1590082)).status == "failed"


async def test_status_is_failed_when_the_database_fails(pool, caplog):
    await pool.execute("DROP TABLE onrc_company")

    assert (await onrc.fetch_status(pool, 1590082)).status == "failed"
    assert "registry fetch failed: UndefinedTableError" in caplog.text


async def test_status_lets_cancellation_through():
    class CancelledPool:
        def acquire(self, **kwargs):
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await onrc.fetch_status(CancelledPool(), 1)


async def test_skips_the_download_when_the_date_is_already_imported(pool):
    await run(pool, Portal())
    again = Portal()

    assert await run(pool, again) == date(2026, 12, 3)

    assert not [url for url in again.requested if url.endswith(".csv")]


async def test_force_and_a_newer_date_replace_the_data(pool):
    await run(pool, Portal())
    one = [firm(777, "J40/7/2000")]

    await run(pool, Portal(firms=FIRMS + one), force=True)
    assert (await onrc.fetch_status(pool, 777)).status == "ok"

    assert await run(pool, Portal(day="06.01.2027")) == date(2027, 1, 6)
    assert (await onrc.fetch_status(pool, 777)).status == "not_found"
    assert await pool.fetchval("SELECT count(*) FROM onrc_import") == 1


async def assert_import_fails_and_keeps_the_data(pool, portal: Portal, error=onrc.ImportFailedError, match=None):
    await run(pool, Portal())
    before = await stored(pool)

    with pytest.raises(error, match=match):
        await run(pool, portal, force=True)

    assert await stored(pool) == before
    assert (await onrc.fetch_status(pool, 1590082)).facts[0].as_of == date(2026, 12, 3)
    assert await pool.fetchval("SELECT count(*) FROM pg_tables WHERE tablename LIKE 'onrc_stage%'") == 0
    # The lock is free again.
    await run(pool, Portal(), force=True)


async def test_a_broken_download_keeps_the_previous_data(pool):
    async def broken():
        yield csv(STATUS_HEADER, STATUSES)
        raise httpx.ReadError("connection lost")

    portal = Portal(day="06.01.2027")
    portal.files["od_stare_firma.csv"] = broken()

    await assert_import_fails_and_keeps_the_data(pool, portal, httpx.ReadError)


@pytest.mark.parametrize("name", ["od_firme.csv", "od_stare_firma.csv", "n_stare_firma.csv"])
async def test_a_missing_column_fails_the_import(pool, name):
    portal = Portal()
    portal.files[name] = portal.files[name].replace(b"COD", b"KOD").replace(b"CUI^", b"CIF^")

    await assert_import_fails_and_keeps_the_data(pool, portal, match=f"{name} has no column")


async def test_columns_are_found_by_name(pool):
    portal = Portal()
    portal.files["od_stare_firma.csv"] = csv("COD^COD_INMATRICULARE", ["1048^J40/1/2000"])

    await run(pool, portal)

    assert values(await onrc.fetch_status(pool, 1590082))[0] == ("registry.status_code.1", 1048)


async def test_too_many_unreadable_lines_fail_the_import(pool):
    portal = Portal(firms=[*FIRMS, "no separators"])

    await assert_import_fails_and_keeps_the_data(pool, portal, match="od_firme.csv: 1 of 14 lines")


async def test_a_few_unreadable_lines_are_counted_and_skipped(pool, monkeypatch, caplog):
    monkeypatch.setattr(onrc, "MAX_BAD_FRACTION", 0.5)
    caplog.set_level(logging.INFO)
    firms = [*FIRMS, "secret^x", firm("abc", "J40/8/2000"), firm(888, "J40/9/2000") + "^extra"]
    portal = Portal(firms=firms)
    portal.files["od_firme.csv"] += b"\xff^1^J^d^SRL\r\n"

    await run(pool, portal)

    assert [row[0] for row in await stored(pool)] == [222, 333, 1590082, 1590082]
    assert "od_firme.csv: 4 unreadable lines" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize(
    "portal",
    [
        Portal(firms=FIRMS[:1], statuses=STATUSES),
        Portal(statuses=STATUSES[:1]),
    ],
    ids=["companies", "statuses"],
)
async def test_an_implausibly_small_file_fails_the_import(pool, portal):
    await assert_import_fails_and_keeps_the_data(pool, portal, match="too small")


@pytest.mark.parametrize(
    "portal", [Portal(firms=[]), Portal(statuses=[]), Portal(names=[])], ids=["companies", "statuses", "names"]
)
async def test_an_empty_first_import_fails(pool, portal):
    with pytest.raises(onrc.ImportFailedError, match="too small"):
        await run(pool, portal)

    assert (await onrc.fetch_status(pool, 1590082)).status == "failed"


async def test_a_cancelled_import_keeps_the_previous_data_and_blocks_a_second_one(pool):
    await run(pool, Portal())
    before = await stored(pool)
    started = asyncio.Event()

    async def hanging():
        yield csv(STATUS_HEADER, STATUSES)
        started.set()
        await asyncio.Event().wait()

    portal = Portal(day="06.01.2027")
    portal.files["od_stare_firma.csv"] = hanging()
    first = asyncio.create_task(run(pool, portal))
    await asyncio.wait_for(started.wait(), 5)

    second = Portal()
    with pytest.raises(onrc.ImportFailedError, match="another registry import is running"):
        await run(pool, second, force=True)
    assert second.requested == []

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await stored(pool) == before
    await run(pool, Portal(), force=True)


async def test_follows_redirects_within_data_gov_ro(pool):
    portal = Portal()
    portal.redirects[FILES + "od_firme.csv"] = "/moved/od_firme.csv"

    await run(pool, portal)

    assert "https://data.gov.ro/moved/od_firme.csv" in portal.requested


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/od_firme.csv",
        "http://data.gov.ro/od_firme.csv",
        "https://data.gov.ro.evil.example/od_firme.csv",
    ],
)
async def test_refuses_redirects_elsewhere(pool, target):
    portal = Portal()
    portal.redirects[FILES + "od_firme.csv"] = target

    with pytest.raises(onrc.ImportFailedError, match="not an HTTPS address on data.gov.ro"):
        await run(pool, portal)

    assert target not in portal.requested


async def test_refuses_a_resource_address_elsewhere(pool):
    portal = Portal()
    portal.datasets[2]["resources"][0]["url"] = "https://evil.example/od_firme.csv"

    with pytest.raises(onrc.ImportFailedError, match="not an HTTPS address"):
        await run(pool, portal)

    assert not [url for url in portal.requested if "evil" in url]


async def test_fails_when_no_dataset_has_the_title(pool):
    portal = Portal()
    portal.datasets = portal.datasets[:1]

    with pytest.raises(onrc.ImportFailedError, match="no dataset"):
        await run(pool, portal)


@pytest.mark.parametrize("organization", [OTHER, None], ids=["another publisher", "no publisher"])
async def test_ignores_datasets_not_published_by_onrc(pool, organization):
    portal = Portal()
    portal.datasets += [
        dataset(f"fake-{title[:5]}", title + "31.01.2027", files, "https://data.gov.ro/fake/", organization)
        for title, files in (
            (FIRMS_TITLE, ["od_firme.csv", "od_stare_firma.csv"]),
            (CODES_TITLE, ["n_stare_firma.csv"]),
        )
    ]

    assert await run(pool, portal) == date(2026, 12, 3)

    assert not [url for url in portal.requested if "/fake/" in url]
    assert [params["fq"] for params in portal.searches] == ["organization:onrc"] * 2


async def test_ignores_dates_later_than_today(pool):
    portal = Portal()
    portal.datasets += [
        dataset("firme-future", FIRMS_TITLE + "04.12.2026", ["od_firme.csv"], "https://data.gov.ro/future/"),
        dataset("coduri-future", CODES_TITLE + "04.12.2026", ["n_stare_firma.csv"], "https://data.gov.ro/future/"),
    ]

    assert await run(pool, portal, today=date(2026, 12, 3)) == date(2026, 12, 3)

    assert not [url for url in portal.requested if "/future/" in url]


@pytest.mark.parametrize(
    "datasets",
    [
        [dataset("fake", FIRMS_TITLE + "31.01.2027", [], organization=OTHER)],
        [dataset("future", FIRMS_TITLE + "02.02.2027", [])],
    ],
    ids=["another publisher", "future date"],
)
async def test_nothing_valid_fails_and_keeps_the_data(pool, datasets):
    portal = Portal()
    portal.datasets = datasets

    await assert_import_fails_and_keeps_the_data(pool, portal, match="no dataset .*Firme")


async def test_logs_how_many_onrc_titles_could_not_be_read(pool, caplog):
    caplog.set_level(logging.INFO)
    portal = Portal()
    portal.datasets = portal.datasets[1:]
    portal.datasets += [
        dataset("month", FIRMS_TITLE + "07 iulie 2024", []),
        dataset("no-such-day", FIRMS_TITLE + "31.02.2026", []),
        dataset("fake", "Altceva", [], organization=OTHER),
    ]

    await run(pool, portal)

    # The two added above, and the code list, which the search for companies also returns here.
    assert "3 ONRC dataset titles could not be read" in caplog.text
