import asyncio
import csv
import io
import logging
import threading
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from test_onrc import in_pieces

from company_check import db
from company_check.sources import funds, onrc, sanctions
from company_check.sources.common import ImportFailedError, ImportRunningError
from company_check.sources.sanctions import CutOffError

LIST_DATE, NOW = date(2026, 12, 18), datetime(2026, 12, 23, 10, tzinfo=UTC)
# As in the real list, among many that are not needed.
HEADER = [
    "fileGenerationDate",
    "Entity_LogicalId",
    "Entity_EU_ReferenceNumber",
    "Entity_Remark",
    "Entity_SubjectType",
    "NameAlias_LastName",
    "NameAlias_WholeName",
    "Address_City",
]


def row(
    name="EXEMPLU LISTAT SA", number=1, kind="E", reference=None, remark="", day="18/12/2026", city=""
) -> list[str]:
    reference = f"EU.{number}.10" if reference is None else reference
    return [day, str(number), reference, remark, kind, "", name, city]


def listing(*rows: list[str], header: list[str] = HEADER) -> bytes:
    text = io.StringIO()
    csv.writer(text, delimiter=";", lineterminator="\r\n").writerows([header, *rows])
    return b"\xef\xbb\xbf" + text.getvalue().encode()


class Server:
    """A fake server of the list. Records the requested URLs."""

    def __init__(self, *rows: list[str]) -> None:
        self.content: object = listing(*(rows or [row()]))
        self.answers: list[httpx.Response] = []
        self.requested: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requested.append(str(request.url))
        if self.answers:
            return self.answers.pop(0)
        content = self.content
        return httpx.Response(200, content=in_pieces(content) if isinstance(content, bytes) else content)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self), follow_redirects=True)


@pytest.fixture(autouse=True)
def small_list(monkeypatch):
    monkeypatch.setattr(sanctions, "MIN_NAMES", 1)


async def run(pool, server: Server, **kwargs) -> date:
    async with server.client() as client:
        return await sanctions.import_latest(pool, client, **{"now": NOW} | kwargs)


async def stored(pool) -> list[tuple]:
    rows = await pool.fetch("SELECT search, reference FROM sanctioned_name ORDER BY reference, search")
    return [tuple(line) for line in rows]


async def match(pool, name: str, now: datetime = NOW):
    return await sanctions.fetch_match(pool, name, now)


def values(result) -> dict[str, object]:
    return {fact.id: fact.value for fact in result.facts}


# --- What is stored ---


async def test_the_names_of_enterprises_are_stored_with_their_references(pool):
    server = Server(
        row("Exemplu Listat S.A."),
        # Another alias, the same one again, and a row with an address.
        row("ALT NUME", remark='two\nlines; and a "quote"'),
        row("EXEMPLU-LISTAT"),
        row("", city="Oraș"),
        row("AL DOILEA", 2, reference=""),
    )

    assert await run(pool, server) == LIST_DATE

    assert await stored(pool) == [("AL DOILEA", "2"), ("ALT NUME", "EU.1.10"), ("EXEMPLU LISTAT", "EU.1.10")]
    assert await pool.fetchval("SELECT file_date FROM sanctions_import") == LIST_DATE
    assert server.requested == [sanctions.LIST_URL]


async def test_nothing_of_people_is_stored_or_logged(pool, caplog):
    """The type decides, whatever the rest of the row looks like."""
    caplog.set_level(logging.DEBUG)
    kinds = ["P", "", "p", "person", "e", " ", "X"]
    people = [row("PERSOANA SECRETA SRL", number, kind) for number, kind in enumerate(kinds, 10)]

    await run(pool, Server(row(), *people))

    assert await stored(pool) == [("EXEMPLU LISTAT", "EU.1.10")]
    assert "SECRET" not in caplog.text and "LISTAT" not in caplog.text


@pytest.mark.parametrize("name", ["A", "S.A.", "SRL", "- -", "X SRL"])
async def test_a_name_too_short_to_compare_is_not_stored(pool, name):
    await run(pool, Server(row(), row(name, 2)))

    assert await stored(pool) == [("EXEMPLU LISTAT", "EU.1.10")]


async def test_only_the_official_host_is_asked(pool):
    for target in ("https://data.gov.ro/x", "http://webgate.ec.europa.eu/x", "https://webgate.ec.europa.eu.example/x"):
        server = Server()
        server.answers = [httpx.Response(302, headers={"location": target})]
        with pytest.raises(ImportFailedError, match="is not an HTTPS address on webgate.ec.europa.eu"):
            await run(pool, server)
        assert len(server.requested) == 1
    server = Server()
    server.answers = [httpx.Response(302, headers={"location": "/other"})]
    assert await run(pool, server) == LIST_DATE


# --- A list that is cut off ---

WHOLE = [row(f"EXEMPLU {number}", number, remark="a;\r\nb") for number in range(1, 11)]


async def assert_import_fails_and_keeps_the_data(pool, server: Server, error=ImportFailedError, match=None, **kwargs):
    before = await stored(pool), await pool.fetch("SELECT * FROM sanctions_import")
    with pytest.raises(error, match=match):
        await run(pool, server, **kwargs)
    assert (await stored(pool), await pool.fetch("SELECT * FROM sanctions_import")) == before


@pytest.mark.parametrize("imported", [False, True], ids=["first", "later"])
async def test_a_list_cut_off_at_any_point_is_never_stored(pool, monkeypatch, imported):
    monkeypatch.setattr(sanctions, "MIN_NAMES", 9)
    # A new date, so that nothing is skipped.
    whole = listing(*([*line[:0], "19/12/2026", *line[1:]] for line in WHOLE))
    if imported:
        await run(pool, Server(*WHOLE))
    before = await stored(pool)
    # Only between two rows, or two lines of a remark, is there a line end. There the number of names tells.
    for end in range(len(whole)):
        try:
            assert len(sanctions._read(whole[:end])[1]) < 10
            assert whole[:end].endswith(b"\r\n")
        except ImportFailedError:
            pass

    for end in [0, 3, 400, len(whole) - 1, whole.index(b"19/12/2026;8;")]:
        server = Server()
        server.content = whole[:end]
        with pytest.raises(ImportFailedError):
            await run(pool, server)
    assert await stored(pool) == before


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda whole: whole[:-2], "its last line has no end"),
        (lambda whole: whole + b"18/12/2026;11;EU.11.10;\r\n", "row 11 is not whole"),
        (lambda whole: whole + b'18/12/2026;11;EU.11.10;"SECRET\r\n', r"cannot be read to its end \(Error\)"),
        (lambda whole: whole + b"\xc8\r\n", r"cannot be read to its end \(UnicodeDecodeError\)"),
        (lambda whole: whole.replace(b"EU.3.10;", b"EU.3.10;;", 1), "row 3 is not whole"),
    ],
    ids=["line end", "columns", "quote", "character", "a damaged row"],
)
async def test_each_sign_of_a_cut_is_seen(pool, change, said):
    server = Server()
    server.content = change(listing(*WHOLE))

    with pytest.raises(CutOffError, match=said) as error:
        await run(pool, server)
    assert "SECRET" not in str(error.value) and await stored(pool) == []


@pytest.mark.parametrize("force", [False, True])
async def test_a_first_list_with_too_few_names_is_refused(pool, monkeypatch, force):
    """One that is cut off between two rows has no other sign."""
    monkeypatch.setattr(sanctions, "MIN_NAMES", 11)

    await assert_import_fails_and_keeps_the_data(
        pool, Server(*WHOLE), CutOffError, "10 names, expected 11", force=force
    )


LATER = [row(f"EXEMPLU {number}", number, day="19/12/2026") for number in range(1, 101)]


async def test_a_later_list_that_is_a_little_smaller_is_refused_unless_forced(pool):
    """Real removals are few. Each name that is lost would read as not on the list."""
    await run(pool, Server(*(row(f"EXEMPLU {number}", number) for number in range(1, 101))))

    server = Server(*LATER[:96])
    said = "96 names of 96 organisations, previously 100 of 100.*use --force"
    await assert_import_fails_and_keeps_the_data(pool, server, CutOffError, said)
    assert await run(pool, Server(*LATER[:97])) == date(2026, 12, 19)
    assert len(await stored(pool)) == 97

    # The owner has seen that so many were removed.
    assert await run(pool, Server(*LATER[:50]), force=True) == date(2026, 12, 19)
    assert len(await stored(pool)) == 50
    broken = Server()
    broken.content = listing(*LATER[:50])[:-2]
    await assert_import_fails_and_keeps_the_data(pool, broken, CutOffError, force=True)


async def test_the_floor_holds_for_a_later_list_too(pool, monkeypatch):
    """Small steps, each within the share, must not lead below it."""
    await run(pool, Server(*(row(f"EXEMPLU {number}", number) for number in range(1, 101))))
    monkeypatch.setattr(sanctions, "MIN_NAMES", 99)

    server = Server(*LATER[:98])
    await assert_import_fails_and_keeps_the_data(pool, server, CutOffError, "98 names, expected 99.*use --force")

    assert await run(pool, server, force=True) == date(2026, 12, 19)
    # The same list again is no new one.
    assert await run(pool, server) == date(2026, 12, 19)


async def test_a_later_list_with_fewer_organisations_is_refused_whatever_the_number_of_names(pool):
    many = [row(f"ALT NUME {number}", 1, day="19/12/2026") for number in range(100)]
    await run(pool, Server(*(row(f"EXEMPLU {number}", number) for number in range(1, 101))))

    server = Server(*many, *LATER[:96])
    await assert_import_fails_and_keeps_the_data(pool, server, CutOffError, "196 names of 96 organisations")


async def test_fewer_bytes_than_the_server_stated_are_a_failed_download(pool):
    content = listing(*WHOLE)
    server = Server()
    server.answers = [
        httpx.Response(200, content=in_pieces(content), headers={"content-length": str(len(content) + 1)})
    ]

    await assert_import_fails_and_keeps_the_data(pool, server, httpx.RemoteProtocolError)

    server.answers = [httpx.Response(200, content=in_pieces(content), headers={"content-length": str(len(content))})]
    assert await run(pool, server) == LIST_DATE


async def test_a_download_that_breaks_off_or_never_ends_stores_nothing(pool, monkeypatch):
    async def broken():
        yield listing(*WHOLE)
        raise httpx.ReadTimeout("SECRET")

    server = Server()
    server.content = broken()
    await assert_import_fails_and_keeps_the_data(pool, server, httpx.ReadTimeout)

    async def endless():
        yield listing(*WHOLE)
        while True:
            await asyncio.sleep(0.01)
            yield b""

    monkeypatch.setattr(sanctions, "MAX_DOWNLOAD_SECONDS", 0.1)
    server.content = endless()
    await asyncio.wait_for(assert_import_fails_and_keeps_the_data(pool, server, TimeoutError), 5)


async def test_a_file_that_is_far_too_large_is_not_read(pool, monkeypatch):
    monkeypatch.setattr(sanctions, "MAX_FILE_BYTES", 100)

    with pytest.raises(ImportFailedError, match="^content: more than 100 bytes$"):
        await run(pool, Server())


@pytest.mark.parametrize(
    ("content", "said"),
    [
        (b"<html>busy</html>\r\n", "has no column fileGenerationDate"),
        (listing(row(), header=[*HEADER[:4], "Kind", *HEADER[5:]]), "has no column Entity_SubjectType$"),
        (listing(row(day="2026-12-18")), "no date that can be read"),
        (listing(), "no date that can be read"),
        (listing(row(day="25/12/2026")), "a date in the future"),
    ],
    ids=["another page", "a column", "a date", "empty", "the future"],
)
async def test_a_file_that_is_not_the_list_is_refused(pool, content, said):
    server = Server()
    server.content = content

    await assert_import_fails_and_keeps_the_data(pool, server, match=said)


# --- Importing again ---


async def test_a_list_that_is_already_there_is_not_stored_again(pool):
    await run(pool, Server(*WHOLE))
    first = await pool.fetchval("SELECT imported_at FROM sanctions_import")

    assert await run(pool, Server(*WHOLE), now=NOW + timedelta(days=1)) == LIST_DATE
    assert await pool.fetchval("SELECT imported_at FROM sanctions_import") == first
    # But it was compared again.
    assert await pool.fetchval("SELECT checked_at FROM sanctions_import") == NOW + timedelta(days=1)

    # Corrected without a new date.
    await run(pool, Server(*WHOLE, row("NOU", 11)))
    assert ("NOU", "EU.11.10") in await stored(pool)
    second = await pool.fetchval("SELECT imported_at FROM sanctions_import")
    assert second > first

    await run(pool, Server(*WHOLE, row("NOU", 11)), force=True)
    assert await pool.fetchval("SELECT imported_at FROM sanctions_import") > second


async def test_only_a_whole_list_moves_the_time_of_the_last_check(pool, monkeypatch):
    async def checked_at() -> datetime:
        return await pool.fetchval("SELECT checked_at FROM sanctions_import")

    async def broken():
        yield listing(*WHOLE)
        raise httpx.ReadTimeout("SECRET")

    async def stalled():
        yield listing(*WHOLE)
        await asyncio.Event().wait()

    await run(pool, Server(*WHOLE))
    assert await checked_at() == NOW

    monkeypatch.setattr(sanctions, "MAX_DOWNLOAD_SECONDS", 0.2)
    older = listing(row(day="17/12/2026"))
    for content in (listing(*WHOLE)[:-2], listing(*WHOLE[:7]), older, b"<html>busy</html>\r\n", broken(), stalled()):
        server = Server()
        server.content = content
        with pytest.raises((ImportFailedError, httpx.ReadTimeout, TimeoutError)):
            await run(pool, server, now=NOW + timedelta(days=1))
        assert await checked_at() == NOW

    changed = Server(*WHOLE, row("NOU", 11))
    for days, force in ((2, False), (3, True)):
        await run(pool, changed, now=NOW + timedelta(days=days), force=force)
        assert await checked_at() == NOW + timedelta(days=days)


async def test_an_older_list_needs_force(pool):
    await run(pool, Server())
    older = Server(row(day="17/12/2026"))

    await assert_import_fails_and_keeps_the_data(pool, older, match="to go back to the older one, use --force")

    assert await run(pool, older, force=True) == date(2026, 12, 17)


async def test_a_cancelled_import_keeps_the_data_and_blocks_a_second_one(pool):
    await run(pool, Server())
    before = await stored(pool)
    started = asyncio.Event()

    async def hanging():
        yield b"x"
        started.set()
        await asyncio.Event().wait()

    server = Server()
    server.content = hanging()
    first = asyncio.create_task(run(pool, server))
    await asyncio.wait_for(started.wait(), 5)

    with pytest.raises(ImportRunningError, match="another import of the EU sanctions list is running"):
        await run(pool, Server())
    # The bot can restart meanwhile.
    await asyncio.wait_for(db.init_schema(pool), 5)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await stored(pool) == before


async def test_the_other_datasets_can_be_imported_at_the_same_time(pool):
    async with pool.acquire() as other, other.transaction():
        for lock in (onrc._IMPORT_LOCK, 7_301_003, funds._IMPORT_LOCK):
            await other.execute("SELECT pg_advisory_xact_lock($1)", lock)

        await run(pool, Server())


async def test_the_list_is_read_outside_the_event_loop(pool, monkeypatch):
    read = sanctions._read

    def recorded(content):
        assert threading.current_thread() is not threading.main_thread()
        return read(content)

    monkeypatch.setattr(sanctions, "_read", recorded)
    assert await run(pool, Server()) == LIST_DATE


async def test_only_the_first_import_drops_stored_reports_and_only_those_that_lacked_it(pool):
    lacking = '{"results": [{"source": "sanctions", "status": "failed"}]}'
    others = '{"results": [{"source": "sanctions", "status": "ok"}, {"source": "vies", "status": "failed"}]}'

    async def cached() -> list[int]:
        return [line["cui"] for line in await pool.fetch("SELECT cui FROM report_cache ORDER BY cui")]

    for cui, text in ((1, lacking), (2, others)):
        await db.save_report(pool, cui, "en", text, datetime(2026, 12, 1, tzinfo=UTC))

    await run(pool, Server())
    assert await cached() == [2]

    await db.save_report(pool, 1, "en", lacking, datetime(2026, 12, 1, tzinfo=UTC))
    await run(pool, Server(), force=True)
    assert await cached() == [1, 2]


# --- What a report gets ---


@pytest.mark.parametrize(
    "name",
    ["EXEMPLU LISTAT SRL", "S.C. Exemplu-Listat S.R.L.", "exemplu  listat", '"EXEMPLU LISTAT" SA', "EXEMPLU LÎSTAT"],
)
async def test_the_same_name_matches_whatever_the_form_and_the_punctuation(pool, name):
    await run(pool, Server(row("Exemplu Listat S.A.")))

    result = await match(pool, name)

    assert (result.source, result.status, result.partial, result.as_of) == ("sanctions", "ok", False, LIST_DATE)
    assert values(result) == {"sanctions.matches": 1, "sanctions.reference.1": "EU.1.10"}
    for fact in result.facts:
        assert (fact.source, fact.source_url, fact.as_of) == ("sanctions", sanctions.PAGE_URL, LIST_DATE)
        assert fact.retrieved_at == result.retrieved_at and fact.retrieved_at.tzinfo


@pytest.mark.parametrize("name", ["EXEMPLU SRL", "LISTAT SRL", "EXEMPLU LISTAT DOI SRL", "UN EXEMPLU LISTAT", "%"])
async def test_a_part_of_a_name_is_no_match(pool, name):
    await run(pool, Server(row(), row("100", 2)))

    result = await match(pool, f"{name} COMPLET" if name == "%" else name)

    assert (result.status, values(result)) == ("ok", {"sanctions.matches": 0})


@pytest.mark.parametrize(
    "name",
    [
        "EXEMPLU LISTAT SRL - ÎN INSOLVENȚĂ",
        "EXEMPLU LISTAT SRL ÎN LICHIDARE",
        "EXEMPLU LISTAT SA - societate în faliment",
    ],
)
async def test_the_state_of_the_company_does_not_hide_a_match(pool, name):
    await run(pool, Server(row()))

    assert values(await match(pool, name)) == {"sanctions.matches": 1, "sanctions.reference.1": "EU.1.10"}


async def test_words_such_as_a_state_that_are_part_of_a_name_are_compared(pool):
    await run(pool, Server(row("CONSULTANȚĂ ÎN INSOLVENȚĂ"), row("CONSULTANȚĂ", 2)))

    assert values(await match(pool, "CONSULTANȚĂ ÎN INSOLVENȚĂ SRL")) == {
        "sanctions.matches": 1,
        "sanctions.reference.1": "EU.1.10",
    }
    # Without a legal form nothing tells whether they are, so either name is a match.
    assert values(await match(pool, "CONSULTANȚĂ ÎN INSOLVENȚĂ"))["sanctions.matches"] == 2


STATES = [
    "- ÎN INSOLVENȚĂ, IN INSOLVENCY",
    "- ÎN INSOLVENȚĂ, IN INSOLVENCY, EN PROCEDURE COLLECTIVE",
    "- IN FALIMENT, IN BANKRUPTCY, EN FAILLITE",
    "ÎN LICHIDARE VOLUNTARĂ",
    "- ÎN CONCORDAT PREVENTIV",
    "- SUSPENDATĂ",
    "ÎN PROCEDURA INSOLVENȚEI",
    "- RADIATĂ",
    "(ÎN DIZOLVARE)",
]


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize(
    "name", ["EXEMPLU LISTAT SRL", "S.C. EXEMPLU LISTAT S.A.", "EXEMPLU LISTAT SCS", "EXEMPLU LISTAT"]
)
async def test_no_wording_of_the_state_hides_a_match(pool, name, state):
    await run(pool, Server(row(), row("ALTUL", 2)))

    result = await match(pool, f"{name} {state}")

    assert (result.status, values(result)) == ("ok", {"sanctions.matches": 1, "sanctions.reference.1": "EU.1.10"})


@pytest.mark.parametrize(
    "name", ["EXEMPLU SA MEDIA SRL", "EXEMPLU RADIATĂ SRL", "EXEMPLU ÎN DIZOLVARE SRL", "EXEMPLU-SA"]
)
async def test_a_name_that_ends_with_its_legal_form_is_not_cut(pool, name):
    await run(pool, Server(row("EXEMPLU"), row("EXEMPLU SA MEDIA", 2)))

    matches = {"EXEMPLU SA MEDIA SRL": 1, "EXEMPLU-SA": 1}.get(name, 0)
    assert values(await match(pool, name))["sanctions.matches"] == matches


async def test_a_key_that_is_too_short_does_not_stop_the_others(pool):
    await run(pool, Server(row("A SA BETA"), row("GAMA", 2)))

    assert values(await match(pool, "A SA BETA"))["sanctions.matches"] == 1
    # That "A" is not on the list cannot be said.
    for name in ("A SA GAMA", "A SRL - RADIATĂ", "A - RADIATĂ"):
        assert (await match(pool, name)).status == "failed"


@pytest.mark.parametrize("name", ["X SRL ÎN FALIMENT", "SRL - ÎN INSOLVENȚĂ"])
async def test_the_state_does_not_make_a_short_name_long_enough(pool, name):
    await run(pool, Server())

    assert (await match(pool, name)).status == "failed"


async def test_several_organisations_with_the_name_are_counted_and_the_first_are_given(pool):
    await run(pool, Server(*(row("EXEMPLU", number) for number in range(1, 6)), row("EXEMPLU SA", 1)))

    assert values(await match(pool, "EXEMPLU SRL")) == {
        "sanctions.matches": 5,
        **{f"sanctions.reference.{number}": f"EU.{number}.10" for number in (1, 2, 3)},
    }


WEEK = timedelta(days=7)


@pytest.mark.parametrize(
    ("since", "partial"), [(timedelta(), False), (WEEK, False), (WEEK + timedelta(seconds=1), True)]
)
async def test_a_list_not_compared_for_more_than_seven_days_is_only_a_partial_answer(pool, since, partial):
    await run(pool, Server())

    for name in ("EXEMPLU LISTAT", "ALTUL"):
        result = await match(pool, name, NOW + since)
        assert (result.status, result.partial, result.retrieved_at) == ("ok", partial, NOW)


async def test_a_list_that_did_not_change_for_months_is_a_whole_answer(pool):
    """Its date is that of the last change, not of the last look."""
    months = timedelta(days=90)
    await run(pool, Server())
    assert (await match(pool, "ALTUL", NOW + months)).partial

    await run(pool, Server(), now=NOW + months)

    result = await match(pool, "ALTUL", NOW + months + timedelta(days=1))
    assert (result.partial, result.as_of, result.retrieved_at) == (False, LIST_DATE, NOW + months)


async def test_without_an_import_the_check_failed(pool, caplog):
    result = await match(pool, "EXEMPLU SRL")

    assert (result.status, result.facts) == ("failed", [])
    assert "sanctions fetch failed: LookupError" in caplog.text and "EXEMPLU" not in caplog.text


@pytest.mark.parametrize("name", ["", "SRL", "X SRL"])
async def test_a_name_that_cannot_be_compared_is_not_said_to_be_absent(pool, name):
    await run(pool, Server())

    assert (await match(pool, name)).status == "failed"


async def test_a_name_is_found_by_an_index(pool):
    async with pool.acquire() as connection:
        await connection.execute("SET enable_seqscan = off")
        plan = await connection.fetch("EXPLAIN SELECT reference FROM sanctioned_name WHERE search = 'X'")
        await connection.execute("RESET enable_seqscan")
    assert "sanctioned_name_search_idx" in str(plan)
