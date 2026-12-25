import asyncio
import logging
from datetime import UTC, date, datetime

import httpx
import pytest
from facts import registry

from company_check import db
from company_check.find import find_companies
from company_check.models import Company, Report, Representatives
from company_check.sources import onrc

FIRMS_TITLE = "Firme înregistrate la Registrul Comerțului până la data de "
CODES_TITLE = (
    "Nomenclatoare utilizate în decodificarea stării firmei, a obiectului de activitate și a versiunii CAEN - "
)
FILES = "https://data.gov.ro/dataset/x/resource/y/download/"

FIRMS_HEADER = "DENUMIRE^CUI^COD_INMATRICULARE^DATA_INMATRICULARE^FORMA_JURIDICA^ADR_JUDET"
STATUS_HEADER = "COD_INMATRICULARE^COD"
NAMES_HEADER = "COD^DENUMIRE"
PEOPLE_HEADER = "COD_INMATRICULARE^PERSOANA_IMPUTERNICITA^CALITATE^DATA_NASTERE^LOCALITATE_NASTERE^ADRESA"


def firm(cui, reg_no, form="SRL", name="ALFA SRL", county="Bucureşti") -> str:
    return f"{name}^{cui}^{reg_no}^01/01/2000^{form}^{county}"


# The name of one of the two companies whose CUI can be checked, so that names can go missing on their own.
MANY_NAMES = "BETA CONSTRUCT SRL"
FIRMS = [
    firm(1590082, "J40/1/2000", "SA", "S.C. \"OMV\" 'PETROM' SA"),
    firm(222, "J40/2/2000", name='"ROMÂNA'),
    firm(337, "J40/3/2000", name=MANY_NAMES),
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
PEOPLE = [
    "J40/1/2000^PERSOANA UNU^administrator^02/03/1961^ORASUL NASTERII^STRADA ASCUNSA",
    "J40/1/2000^PERSOANA UNU^administrator^02/03/1961^ORASUL NASTERII^ALTA ADRESA ASCUNSA",
    "J40/1/2000^PERSOANA DOI^lichidator^^^",
    # A sole trader's, in both ways of telling one.
    "F40/6/2000^PERSOANA F^titular^^^",
    "J40/601/2000^PERSOANA PF^titular^^^",
    "J99/9/2000^PERSOANA FARA FIRMA^administrator^^^",
    "J40/1/2000^ ^administrator^^^",
]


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

    def __init__(self, day="03.12.2026", firms=FIRMS, statuses=STATUSES, names=NAMES, people=PEOPLE) -> None:
        self.day = day
        self.files = {
            "od_firme.csv": csv(FIRMS_HEADER, firms),
            "od_stare_firma.csv": csv(STATUS_HEADER, statuses),
            "n_stare_firma.csv": csv(NAMES_HEADER, names),
            "od_reprezentanti_legali.csv": csv(PEOPLE_HEADER, people),
        }
        self.datasets = [
            dataset("alte", f"Firme radiate de la Registrul Comerțului {day}", ["od_firme.csv"]),
            # Older, but listed first.
            dataset("firme-old", FIRMS_TITLE + "04.11.2026", ["od_firme.csv"], "https://data.gov.ro/old/"),
            dataset(
                "firme-new", FIRMS_TITLE + day, ["od_firme.csv", "od_stare_firma.csv", "od_reprezentanti_legali.csv"]
            ),
            dataset("coduri", CODES_TITLE + day, ["n_stare_firma.csv"]),
        ]
        self.requested: list[str] = []
        self.searches: list[httpx.QueryParams] = []
        self.redirects: dict[str, str] = {}
        # What data.gov.ro says that the sizes of its files are.
        self.sizes: dict[str, int] = {}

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
        size = self.sizes.get(name)
        return httpx.Response(
            200,
            headers={"Content-Range": f"bytes 0-{size - 1}/{size}"} if size else {},
            content=content if not isinstance(content, bytes) else in_pieces(content),
        )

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
        (337, "J40/3/2000", None),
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

    known = await onrc.fetch_status(pool, 337)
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


async def test_a_file_that_ends_too_early_fails_the_import(pool):
    """Lines that are missing at the end look like a shorter file."""
    portal = Portal(day="06.01.2027")
    size = len(portal.files["od_firme.csv"])
    portal.sizes["od_firme.csv"] = size
    await run(pool, portal, today=date(2027, 1, 6))
    portal.files["od_firme.csv"] = portal.files["od_firme.csv"][: size - 5]

    with pytest.raises(httpx.RemoteProtocolError, match="od_firme.csv"):
        await run(pool, portal, today=date(2027, 1, 6), force=True)


@pytest.mark.parametrize(
    "name", ["od_firme.csv", "od_stare_firma.csv", "n_stare_firma.csv", "od_reprezentanti_legali.csv"]
)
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

    assert [row[0] for row in await stored(pool)] == [222, 337, 1590082, 1590082]
    assert "od_firme.csv: 4 unreadable lines" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize(
    "portal",
    [
        Portal(firms=FIRMS[:1], statuses=STATUSES),
        Portal(statuses=STATUSES[:1]),
        Portal(firms=[line.replace(MANY_NAMES, "-") for line in FIRMS]),
        Portal(people=PEOPLE[2:]),
    ],
    ids=["companies", "statuses", "names", "representatives"],
)
async def test_an_implausibly_small_file_fails_the_import(pool, portal, monkeypatch):
    monkeypatch.setattr(onrc, "MIN_FRACTION_OF_PREVIOUS", 0.6)
    await assert_import_fails_and_keeps_the_data(pool, portal, match="too small")


@pytest.mark.parametrize(
    "portal",
    [
        Portal(firms=[]),
        Portal(statuses=[]),
        Portal(names=[]),
        Portal(people=[]),
        Portal(firms=[firm(1590082, "J40/1/2000", name="...")]),
    ],
    ids=["companies", "statuses", "status names", "representatives", "company names"],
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


# --- Names and representatives ---

PEOPLE_WORDS = ("PERSOANA", "ASCUNSA", "ORASUL", "1961")


async def names(pool) -> list[tuple]:
    rows = await pool.fetch("SELECT cui, name, search, struck_off FROM onrc_name ORDER BY cui, name")
    return [tuple(row) for row in rows]


async def test_imports_one_name_for_each_company_and_spelling(pool):
    firms = [
        *FIRMS,
        firm(1590082, "J23/9/2010", "SA", "OMV PETROM S.A."),
        firm(1590082, "J23/9/2010", "SA", "OMV PETROM S.A."),
    ]

    await run(pool, Portal(firms=firms))

    # 222 fails the check digit: it could be neither typed nor chosen.
    assert await names(pool) == [
        (337, MANY_NAMES, " BETA CONSTRUCT ", False),
        (1590082, "OMV PETROM S.A.", " OMV PETROM ", False),
        (1590082, "S.C. \"OMV\" 'PETROM' SA", " OMV PETROM ", False),
    ]


async def test_a_company_is_struck_off_only_if_no_registration_operates(pool):
    moved = [firm(1590082, "J23/9/2010", "SA", "OMV PETROM SA")]
    statuses = ["J40/1/2000^1084", "J23/9/2010^1048", "J40/3/2000^1084"]
    people = ["J23/9/2010^PERSOANA NOUA^administrator^^^"]

    await run(pool, Portal(firms=FIRMS + moved, statuses=statuses, people=people))

    assert {(row[0], row[3]) for row in await names(pool)} == {(337, True), (1590082, False)}


@pytest.mark.parametrize("name", ["", "...", "SRL", "X" * 3000, "Ж" * 3000])
async def test_a_company_without_a_usable_name_is_still_imported(pool, name):
    await run(pool, Portal(firms=[*FIRMS, firm(14399840, "J40/8/2000", name=name)]))

    assert (await onrc.fetch_status(pool, 14399840)).status == "ok"
    assert 14399840 not in [row[0] for row in await names(pool)]


async def test_imports_the_representatives_of_legal_entities_only(pool):
    await run(pool, Portal())

    rows = await pool.fetch("SELECT * FROM onrc_representative ORDER BY name")

    # Nothing but these three columns: no birth date, birth place or address.
    assert [dict(row) for row in rows] == [
        {"cui": 1590082, "name": "PERSOANA DOI", "role": "lichidator"},
        {"cui": 1590082, "name": "PERSOANA UNU", "role": "administrator"},
    ]


async def test_representatives_of_a_registration_left_behind_are_not_kept(pool):
    """A company that moved has a struck-off registration, whose representatives may be former ones."""
    firms = FIRMS + [firm(1590082, "J23/9/2010", "SA", "OMV PETROM SA")]
    people = [*PEOPLE, "J23/9/2010^PERSOANA NOUA^administrator^^^", "J40/3/2000^PERSOANA RADIATA^administrator^^^"]
    statuses = ["J40/1/2000^1084", "J23/9/2010^1048", "J40/3/2000^1084"]

    await run(pool, Portal(firms=firms, people=people, statuses=statuses))

    rows = await pool.fetch("SELECT cui, name FROM onrc_representative ORDER BY cui")
    # The representatives of a company that is struck off altogether are kept.
    assert [tuple(row) for row in rows] == [(337, "PERSOANA RADIATA"), (1590082, "PERSOANA NOUA")]


async def test_fetch_representatives(pool):
    assert await onrc.fetch_representatives(pool, 1590082) is None
    await run(pool, Portal())

    found = await onrc.fetch_representatives(pool, 1590082)

    assert found.file_date == date(2026, 12, 3)
    assert [tuple(person) for person in found.people] == [
        ("PERSOANA UNU", "administrator"),
        ("PERSOANA DOI", "lichidator"),
    ]
    assert (found.status, found.more) == ("ok", 0)
    nobody = await onrc.fetch_representatives(pool, 337)
    assert (nobody.file_date, nobody.people) == (date(2026, 12, 3), [])


async def test_administrators_come_first_and_at_most_ten_are_kept(pool):
    roles = ["administrator judiciar", "administrator", "lichidator", "administrator si reprezentant"]
    people = [f"J40/1/2000^PERSOANA {n:02}^{role}^^^" for role in roles for n in range(4)]
    await run(pool, Portal(people=people))

    found = await onrc.fetch_representatives(pool, 1590082)

    assert [person.role for person in found.people] == [roles[1]] * 4 + [roles[3]] * 4 + [roles[0]] * 2
    assert found.more == 6


async def test_those_who_run_a_company_come_before_those_who_supervise_it(pool):
    roles = ["membru în consiliul de supraveghere", "membru în directorat", "reprezentant legal"]
    await run(pool, Portal(people=[f"J40/1/2000^PERSOANA^{role}^^^" for role in roles]))

    found = await onrc.fetch_representatives(pool, 1590082)

    assert [person.role for person in found.people] == [roles[1], roles[2], roles[0]]


async def cache(pool, *cuis):
    for cui in cuis:
        for lang in ("ro", "en"):
            await db.save_report(pool, cui, lang, "{}", datetime(2026, 12, 1, tzinfo=UTC))


async def cached(pool) -> set[int]:
    return {row["cui"] for row in await pool.fetch("SELECT cui FROM report_cache")}


async def test_an_import_drops_the_cached_reports_of_companies_with_a_shared_number(pool):
    await cache(pool, 14399840, 337, 1590082, 999)

    await run_shared(pool, firm(14399840, SHARED), firm(337, SHARED, name=MANY_NAMES))

    assert await cached(pool) == {1590082, 999}


async def test_an_import_drops_the_cached_reports_that_ask_for_one(pool):
    await cache(pool, 1590082)
    asks = registry().model_copy(update={"representatives": Representatives(status="not_imported")})
    report = Report(
        company=Company(cui=19, name="EXEMPLU SRL", reg_no="", is_legal_entity=True),
        results=[asks],
        flags=[],
        sentences=[],
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    await db.save_report(pool, 19, "ro", report.model_dump_json(), report.created_at)

    await run(pool, Portal())

    assert await cached(pool) == {1590082}


async def test_reports_can_be_saved_until_the_end_of_an_import(pool, monkeypatch):
    await cache(pool, 14399840)
    swap = onrc._swap_names

    async def save_meanwhile(connection):
        # The longest step. A check that ends now must not wait for the import.
        await asyncio.wait_for(cache(pool, 14399840), 5)
        await swap(connection)

    monkeypatch.setattr(onrc, "_swap_names", save_meanwhile)

    await run_shared(pool, firm(14399840, SHARED), firm(337, SHARED, name=MANY_NAMES))

    assert await cached(pool) == set()


async def test_a_check_does_not_wait_while_the_names_are_swapped(pool, monkeypatch):
    await run(pool, Portal())
    swap = onrc._swap_names
    checked = []

    async def check_after(connection):
        await swap(connection)
        # The names are locked from here to the end of the import.
        async with asyncio.timeout(5):
            checked.append(await onrc.fetch_status(pool, 1590082))
            checked.append(await onrc.fetch_representatives(pool, 1590082))

    monkeypatch.setattr(onrc, "_swap_names", check_after)

    await run(pool, Portal(), force=True)

    assert [found.status for found in checked] == ["ok", "ok"]


async def test_a_failed_import_drops_no_cached_report(pool):
    await run(pool, Portal())
    await cache(pool, 14399840)

    with pytest.raises(onrc.ImportFailedError):
        firms = [firm(14399840, SHARED, name="ZARVON SRL"), firm(337, SHARED, name=MANY_NAMES)]
        await run(pool, Portal(day="06.01.2027", firms=firms), today=date(2027, 1, 7))

    assert await cached(pool) == {14399840}


@pytest.mark.parametrize("table", ["onrc_name", "onrc_representative"])
async def test_data_missing_from_an_older_import_is_imported_with_the_same_date(pool, table):
    await run(pool, Portal())
    await pool.execute(f"DELETE FROM {table}")

    # As before for checks by CUI, meanwhile.
    assert (await onrc.fetch_status(pool, 1590082)).status == "ok"
    if table == "onrc_representative":
        assert await onrc.fetch_representatives(pool, 1590082) is None

    await run(pool, Portal())

    assert await pool.fetchval(f"SELECT count(*) FROM {table}") == 2


async def test_older_files_do_not_replace_newer_ones_that_lack_names(pool, caplog):
    await run(pool, Portal())
    await pool.execute("DELETE FROM onrc_name")

    assert await run(pool, Portal(day="05.11.2026")) == date(2026, 12, 3)

    assert await names(pool) == []
    assert "--force" in caplog.text


async def test_the_name_indexes_survive_an_import(pool):
    query = "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'onrc_name' ORDER BY 1"
    before = await pool.fetch(query)

    await run(pool, Portal())
    await run(pool, Portal(), force=True)

    assert await pool.fetch(query) == before
    assert len(before) == 2
    assert await pool.fetchval("SELECT to_regclass('onrc_name_new')") is None


async def test_a_search_works_on_the_same_connections_after_an_import(pool):
    await run(pool, Portal())
    found = await find_companies(pool, "beta")
    assert [(match.cui, match.name, match.reg_no) for match in found.matches] == [(337, MANY_NAMES, "J40/3/2000")]

    renamed = [line.replace(MANY_NAMES, "GAMMA SRL") for line in FIRMS]
    await run(pool, Portal(firms=renamed), force=True)

    assert (await find_companies(pool, "beta")).matches == []
    assert [match.cui for match in (await find_companies(pool, "gamma")).matches] == [337]


async def test_names_can_be_read_while_an_import_runs(pool):
    await run(pool, Portal())
    before = await names(pool)
    started = asyncio.Event()

    async def hanging():
        yield csv(FIRMS_HEADER, FIRMS)
        started.set()
        await asyncio.Event().wait()

    portal = Portal(day="06.01.2027")
    portal.files["od_firme.csv"] = hanging()
    task = asyncio.create_task(run(pool, portal))
    await asyncio.wait_for(started.wait(), 5)

    assert await asyncio.wait_for(names(pool), 5) == before

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_logs_hold_nothing_about_people(pool, monkeypatch, caplog):
    monkeypatch.setattr(onrc, "MAX_BAD_FRACTION", 0.5)
    caplog.set_level(logging.DEBUG)

    await run(pool, Portal(people=[*PEOPLE, "PERSOANA FARA COLOANE", "^PERSOANA FARA COD^administrator^^^"]))

    assert "od_reprezentanti_legali.csv: 2 unreadable lines" in caplog.text
    assert not [word for word in PEOPLE_WORDS if word in caplog.text]


# --- Registration numbers that belong to more than one company ---

SHARED = "J40/50/2000"


async def run_shared(pool, *firms, statuses=(), people=()):
    await run(pool, Portal(firms=[*FIRMS, *firms], statuses=[*STATUSES, *statuses], people=[*PEOPLE, *people]))


@pytest.mark.parametrize(
    "other",
    [
        firm(337, SHARED, name=MANY_NAMES),
        firm(601, SHARED, "PF"),
        firm("", SHARED),
        firm(0, SHARED),
        firm(222, SHARED, name='"ROMÂNA'),
    ],
    ids=["company", "sole trader", "no CUI", "zero", "wrong check digit"],
)
async def test_nothing_is_attributed_through_a_shared_number(pool, other, caplog):
    caplog.set_level(logging.INFO)
    await run_shared(
        pool,
        firm(14399840, SHARED, name="ZARVON SRL"),
        other,
        statuses=[f"{SHARED}^1107", f"{SHARED}^1084"],
        people=[f"{SHARED}^PERSOANA STRAINA^administrator^^^"],
    )

    result = await onrc.fetch_status(pool, 14399840)
    people = await onrc.fetch_representatives(pool, 14399840)

    assert (result.status, result.facts, result.as_of) == ("failed", [], date(2026, 12, 3))
    assert (people.status, people.people) == ("unavailable", [])
    assert not await pool.fetchval("SELECT count(*) FROM onrc_representative WHERE name = 'PERSOANA STRAINA'")
    (match,) = (await find_companies(pool, "zarvon")).matches
    assert (match.cui, match.struck_off) == (14399840, False)
    assert "1 registration numbers with more than one CUI" in caplog.text and SHARED not in caplog.text


async def test_a_number_repeated_for_one_company_is_not_shared(pool):
    await run_shared(
        pool, firm(14399840, SHARED), firm("14399840 ", SHARED, name="ALT NUME SRL"), statuses=[f"{SHARED}^1107"]
    )

    result = await onrc.fetch_status(pool, 14399840)

    assert (result.status, result.partial, len(result.facts)) == ("ok", False, 2)


async def test_another_number_of_the_company_still_counts(pool):
    await run_shared(
        pool,
        firm(14399840, SHARED, name="ZARVON SRL"),
        firm(337, SHARED, name=MANY_NAMES),
        firm(14399840, "J12/5/2000", name="ZARVON SRL"),
        statuses=[f"{SHARED}^1107", "J12/5/2000^1084"],
        people=["J12/5/2000^PERSOANA PROPRIE^administrator^^^", f"{SHARED}^PERSOANA STRAINA^administrator^^^"],
    )

    result = await onrc.fetch_status(pool, 14399840)
    people = await onrc.fetch_representatives(pool, 14399840)

    assert (result.status, result.partial) == ("ok", True)
    assert [fact.value for fact in result.facts if fact.key == "status_code"] == [1084]
    # The company may have moved to the shared number, so this is not known to be its end, nor who runs it now.
    (match,) = (await find_companies(pool, "zarvon")).matches
    assert not match.struck_off
    assert (people.status, people.people) == ("partial", [])


async def test_people_of_the_number_that_is_not_shared(pool):
    await run_shared(
        pool,
        firm(14399840, SHARED),
        firm(337, SHARED, name=MANY_NAMES),
        firm(14399840, "J12/5/2000"),
        statuses=["J12/5/2000^1048"],
        people=["J12/5/2000^PERSOANA PROPRIE^administrator^^^", f"{SHARED}^PERSOANA STRAINA^administrator^^^"],
    )

    people = await onrc.fetch_representatives(pool, 14399840)

    assert (people.status, [person.name for person in people.people]) == ("partial", ["PERSOANA PROPRIE"])


async def test_representatives_of_a_company_that_is_not_in_the_file(pool):
    await run(pool, Portal())

    assert (await onrc.fetch_representatives(pool, 14399840)).status == "unavailable"
    assert (await onrc.fetch_representatives(pool, 337)).status == "ok"


@pytest.mark.parametrize(
    ("written", "county"),
    [
        ("Bucureşti", "B"),
        ("MUNICIPIUL BUCUREȘTI", "B"),
        ("Bistriţa-Năsăud", "BN"),
        ("Caraș-Severin", "CS"),
        ("Satu Mare ", "SM"),
        ("Județul Cluj", "CJ"),
        ("", ""),
        ("Altundeva", ""),
    ],
)
async def test_the_county_of_a_company(pool, written, county):
    await run(pool, Portal(firms=[*FIRMS, firm(14399840, "J2025000001001", name="ZARVON SRL", county=written)]))

    [match] = (await find_companies(pool, "zarvon")).matches
    assert (match.reg_no, match.county) == ("J2025000001001", county)


async def test_the_county_is_that_of_the_registration_that_is_not_struck_off(pool):
    moved = [
        firm(14399840, "J12/9/2000", name="ZARVON SRL", county="Cluj"),
        firm(14399840, "J36/9/2005", name="ZARVON SRL", county="Tulcea"),
    ]
    await run(pool, Portal(firms=[*FIRMS, *moved], statuses=[*STATUSES, "J12/9/2000^1084", "J36/9/2005^1048"]))

    [match] = (await find_companies(pool, "zarvon")).matches
    assert (match.reg_no, match.county) == ("J36/9/2005", "TL")


async def test_an_import_from_before_the_counties_is_made_again(pool):
    await run(pool, Portal())
    await pool.execute("ALTER TABLE onrc_company DROP COLUMN county")
    await db.init_schema(pool)
    [match] = (await find_companies(pool, "omv petrom")).matches
    assert match.county == ""

    await run(pool, Portal())

    [match] = (await find_companies(pool, "omv petrom")).matches
    assert match.county == "B"


async def test_an_import_from_before_shared_numbers_is_made_again(pool):
    await run(pool, Portal())
    await pool.execute("ALTER TABLE onrc_company DROP COLUMN shared")
    await db.init_schema(pool)
    assert (await onrc.fetch_status(pool, 1590082)).status == "ok"
    again = Portal()

    await run(pool, again)

    assert [url for url in again.requested if url.endswith("od_firme.csv")]


@pytest.mark.parametrize("cui", ["abc", "9" * 19])
async def test_a_sole_trader_with_an_odd_cui_is_no_unreadable_line(pool, cui, caplog):
    await run_shared(pool, firm(14399840, SHARED), firm(cui, SHARED, "PF"))

    assert "unreadable" not in caplog.text
    assert (await onrc.fetch_status(pool, 14399840)).status == "failed"
