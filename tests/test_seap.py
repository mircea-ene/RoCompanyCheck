import asyncio
import io
import logging
import threading
import zipfile
from datetime import UTC, date, datetime

import httpx
import pytest
from sheets import ods, xlsx
from test_onrc import in_pieces

from company_check import db
from company_check.models import Award
from company_check.sources import onrc, seap
from company_check.sources.common import ImportFailedError, ImportRunningError

HEADER = [
    "Autoritate contractanta",
    "CUI autoritate contractanta",
    "Tip anunt",
    "Tip procedura",
    "Numar anunt initiere",
    "Data publicare",
    "Tip legislatie",
    "Tip incheiere contract",
    "Tip contract",
    "Tip criterii de atribuire",
    "Cod CPV",
    "Denumire CPV",
    "Numar lot",
    "Numar anunt atribuire",
    "Data publicare",
    "Data contract",
    "Numar contract",
    "Incheiat prin",
    "Valoare contract (RON)",
    "Ofertant castigator",
    "CUI ofertant castigator",
]
WINNER, OTHER_WINNER = 14399840, 1590082
SIGNED = date(2025, 2, 3)
TODAY = date(2025, 8, 1)
PUBLISHER = {"id": "beacf546-61b3-4211-a447-0d20ec8e01f4"}
FILES = "https://data.gov.ro/dataset/x/resource/"


def row(
    winner=f"RO {WINNER}",
    number: object = "C1",
    value: object = 1000,
    kind="Fara acord cadru",
    signed: object = SIGNED,
    notice="CAN1",
    buyer_cui: object = 4267117,
    buyer="COMUNA EXEMPLU",
    subject="Servicii de test",
    lot=1,
) -> list:
    published = date(2025, 3, 1)
    start = [buyer, buyer_cui, "a", "b", "CN1", published, "c", "d", "e", "f", "79000000-4", subject, lot]
    return [*start, notice, published, signed, number, kind, value, "EXEMPLU SRL", winner]


def sheet(*rows: list) -> list[list]:
    return [HEADER, *rows]


def workbook(*rows: list) -> bytes:
    return xlsx({"Sheet1": sheet(*rows)})


def resource(name: str, file: str, modified: str | None = "2025-07-03T09:32:34", created="2025-01-01T00:00:00") -> dict:
    return {"id": file, "name": name, "url": FILES + file, "last_modified": modified, "created": created}


class Portal:
    """A fake data.gov.ro with three quarters. Records the requested URLs."""

    def __init__(self) -> None:
        self.datasets = {
            "achizitii-publice-2024": [
                resource("Contracte publicate T III 2024", "old.xls"),
                resource("Contracte T IV", "q4.xlsx"),
                resource("Date din modificare contract T IV", "changes.xlsx"),
            ],
            "achizitii-publice-2025": [
                resource("Achiziții directe T1 2025", "direct.xlsx"),
                resource("Contracte T1 2025", "q1.xlsx"),
                resource("Contracte TII 2025", "q2.xlsx"),
                resource("Date din modificare contract publicate în SEAP TII 2025", "changes2.xlsx"),
            ],
        }
        self.publishers: dict[str, dict | None] = {}
        self.files: dict[str, object] = {
            "q4.xlsx": workbook(row(number="A")),
            "q1.xlsx": workbook(row(number="B")),
            "q2.xlsx": workbook(row(number="C")),
        }
        self.sizes: dict[str, int] = {}
        self.redirects: dict[str, str] = {}
        self.requested: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requested.append(str(request.url))
        if request.url.path == "/api/3/action/package_show":
            name = request.url.params["id"]
            if name not in self.datasets:
                return httpx.Response(404, json={"success": False})
            organization = self.publishers.get(name, PUBLISHER)
            result = {"name": name, "organization": organization, "resources": self.datasets[name]}
            return httpx.Response(200, json={"success": True, "result": result})
        name = request.url.path.rpartition("/")[2]
        if name in self.redirects:
            return httpx.Response(302, headers={"Location": self.redirects[name]})
        content, size = self.files[name], self.sizes.get(name)
        return httpx.Response(
            200,
            headers={"Content-Range": f"bytes 0-{size - 1}/{size}"} if size else {},
            content=in_pieces(content) if isinstance(content, bytes) else content,
        )

    @property
    def downloaded(self) -> list[str]:
        return [url.rpartition("/")[2] for url in self.requested if url.startswith(FILES)]

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self), follow_redirects=True)


@pytest.fixture
def portal():
    return Portal()


async def run(pool, portal: Portal, **kwargs) -> str:
    async with portal.client() as client:
        return await seap.import_latest(pool, client, **{"today": TODAY} | kwargs)


async def stored(pool, columns="cui, number") -> list[tuple]:
    return [tuple(row) for row in await pool.fetch(f"SELECT {columns} FROM seap_contract ORDER BY number, cui")]


async def imported(pool) -> dict:
    return dict(await pool.fetchrow("SELECT * FROM seap_import"))


@pytest.mark.parametrize(
    "written",
    [
        "RO 14399840",
        "14399840",
        "RO14399840",
        "ro 14399840",
        "Ro14399840",
        "R14399840",
        "R 14399840",
        "RO  14399840",
        "RO-14399840",
        "RO.14399840",
        "RO14399840,",
        " RO14399840 ",
        "RO\xa014399840",
        14399840.0,
        14399840,
    ],
)
def test_a_romanian_winner(written):
    assert seap.winner_cui(written) == WINNER


@pytest.mark.parametrize(
    "written",
    [
        "PL14399840",
        "DE 14399840",
        "NL 123B01",
        "CZ-14399840",
        "14399840 PL",
        "14399840B01",
        "RO14399840; RO1590082",
        "14399840/1590082",
        "14399840 1590082",
        "J14399840",
        "RORO14399840",
        "014399840",
        # A wrong check digit, and too long.
        "RO14399841",
        14399841.0,
        1234567890123.0,
        14399840.5,
        float("nan"),
        float("inf"),
        "١٤٣٩٩٨٤٠",
        "",
        "-",
        None,
        True,
        SIGNED,
    ],
)
def test_a_winner_that_is_not_a_romanian_company(written):
    assert seap.winner_cui(written) is None


async def test_imports_every_quarter_and_what_it_holds(pool, portal):
    portal.files["q1.xlsx"] = workbook(row(number=133, value=1000.5, winner=WINNER))

    assert await run(pool, portal) == "2025-Q2"

    columns = "cui, buyer_cui, buyer, number, signed, kind, value, notice, subject"
    first = await stored(pool, columns)
    assert first[0] == (
        WINNER,
        4267117,
        "COMUNA EXEMPLU",
        "133",
        SIGNED,
        "contract",
        1001,
        "CAN1",
        "Servicii de test",
    )
    assert [line[3] for line in first] == ["133", "A", "C"]
    data = await imported(pool)
    assert (data["first_quarter"], data["last_quarter"], data["missing"]) == ("2024-Q4", "2025-Q2", [])
    assert data["dataset_url"] == "https://data.gov.ro/dataset/achizitii-publice-2025"
    assert data["imported_at"].tzinfo is not None
    # Neither older quarters nor other kinds of files.
    assert portal.downloaded == ["q4.xlsx", "q1.xlsx", "q2.xlsx"]


async def test_the_format_comes_from_the_content_and_not_from_the_name(pool, portal):
    portal.files["q1.xlsx"] = ods({"Sheet1": sheet(row(number=133, value=7), row(number="B", winner=WINNER))})

    await run(pool, portal)

    assert await stored(pool, "number, signed, value") == [
        ("133", SIGNED, 7),
        ("A", SIGNED, 1000),
        ("B", SIGNED, 1000),
        ("C", SIGNED, 1000),
    ]


@pytest.mark.parametrize("make", [xlsx, ods])
async def test_a_second_sheet_is_read_and_a_legend_is_not(pool, portal, make):
    legend = [["Coloana", "Explicatie"], ["CUI ofertant castigator", "text"]]
    portal.files["q1.xlsx"] = make(
        {"Sheet": sheet(row(number="B1")), "Legenda": legend, "Gol": [], "Sheet (2)": sheet(row(number="B2"))}
    )

    await run(pool, portal)

    assert [number for _, number in await stored(pool)] == ["A", "B1", "B2", "C"]


async def test_the_kinds_of_contract(pool, portal):
    portal.files["q1.xlsx"] = workbook(
        row(number="1", kind="Fara acord cadru"),
        row(number="2", kind="Cu acord cadru"),
        row(number="3", kind="Cu acord cadru subsecvent"),
    )

    await run(pool, portal)

    assert (await stored(pool, "kind"))[:3] == [("contract",), ("framework",), ("call_off",)]


async def test_a_contract_is_kept_once_for_each_winner_with_its_highest_value(pool, portal):
    portal.files["q1.xlsx"] = workbook(
        row(number="B", value=5, lot=1),
        row(number="B", value="", lot=2),
        row(number="B", value=9, lot=3),
        row(number="B", value=7, lot=4, winner=OTHER_WINNER),
        row(number="B", value=1, notice="CAN2"),
    )
    # Published again in the next quarter.
    portal.files["q2.xlsx"] = workbook(row(number="B", value=8))

    await run(pool, portal)

    kept = [tuple(line) for line in await pool.fetch("SELECT cui, notice, value FROM seap_contract WHERE number = 'B'")]
    assert sorted(kept) == [(OTHER_WINNER, "CAN1", 7), (WINNER, "CAN1", 9), (WINNER, "CAN2", 1)]


async def test_a_value_that_is_not_given_stays_unknown(pool, portal):
    portal.files["q1.xlsx"] = workbook(row(number="B", value=""), row(number="B2", value=0))

    await run(pool, portal)

    assert await stored(pool, "number, value") == [("A", 1000), ("B", None), ("B2", 0), ("C", 1000)]


async def test_a_contract_number_that_the_sheet_turned_into_a_date(pool, portal):
    portal.files["q1.xlsx"] = workbook(row(number=date(2025, 3, 12)), row(number=12.5))

    await run(pool, portal)

    assert [number for _, number in await stored(pool)][:2] == ["12.03.2025", "12.5"]


async def test_winners_that_are_not_romanian_are_only_counted(pool, portal, caplog):
    caplog.set_level(logging.INFO)
    portal.files["q1.xlsx"] = workbook(row(number="B"), row(winner="PL14399840", buyer="SECRET"), row(winner="SECRET"))

    await run(pool, portal)

    assert await stored(pool) == [(WINNER, "A"), (WINNER, "B"), (WINNER, "C")]
    assert "2025-Q1: 3 rows read, 1 kept, 2 without the CUI of a Romanian company" in caplog.text
    assert "SECRET" not in caplog.text and "EXEMPLU" not in caplog.text


def stray_header() -> list:
    return row(buyer="AUTORITATE", buyer_cui="CUI_AUTORITATE", signed="DATA_CONTRACT", kind="INCHEIAT_PRIN")


async def test_a_header_among_the_data_is_skipped(pool, portal, caplog):
    portal.files["q1.xlsx"] = workbook(*(row(number=f"B{n}") for n in range(100)), stray_header())

    await run(pool, portal)

    assert len(await stored(pool)) == 102
    assert "2025-Q1: 1 unreadable rows" in caplog.text


async def assert_import_fails_and_keeps_the_data(pool, portal, error=ImportFailedError, match=None, **kwargs):
    await run(pool, Portal())
    before, data = await stored(pool), await imported(pool)

    with pytest.raises(error, match=match):
        await run(pool, portal, **{"force": True} | kwargs)

    assert await stored(pool) == before and await imported(pool) == data
    # The lock is free again.
    await run(pool, Portal(), force=True)


@pytest.mark.parametrize(
    "broken",
    [
        {"kind": "Altfel"},
        {"signed": "ieri"},
        {"signed": ""},
        {"buyer_cui": "X"},
        {"value": "mult"},
        {"value": 1e30},
        {"value": -5},
    ],
    ids=str,
)
async def test_too_many_unreadable_rows_fail_the_import(pool, portal, broken):
    portal.files["q1.xlsx"] = workbook(*(row(number=f"B{n}") for n in range(50)), row(**broken))

    await assert_import_fails_and_keeps_the_data(pool, portal, match="2025-Q1: 1 of 51 rows")


@pytest.mark.parametrize("column", [name for name in HEADER if name in seap.COLUMNS])
async def test_a_missing_column_fails_the_import(pool, portal, column):
    header = [name if name != column else "Altceva" for name in HEADER]
    # Also where another sheet of the file is whole.
    portal.files["q1.xlsx"] = xlsx({"Sheet": sheet(row()), "Sheet (2)": [header, row()]})

    with pytest.raises(ImportFailedError) as raised:
        await run(pool, portal)

    assert f"2025-Q1: a sheet has no column {column}" == str(raised.value)
    assert await stored(pool) == []


@pytest.mark.parametrize("sheets", [{"Legenda": [["a", "b"]]}, {"Sheet": [HEADER]}, {"Sheet": []}], ids=str)
async def test_a_file_without_contracts_fails_the_import(pool, portal, sheets):
    portal.files["q1.xlsx"] = xlsx(sheets)

    await assert_import_fails_and_keeps_the_data(pool, portal, match="2025-Q1: the file has no contracts")


async def test_columns_are_found_by_name(pool, portal):
    portal.files["q1.xlsx"] = xlsx({"Sheet": [[f" {name} " for name in reversed(HEADER)], row(number="B")[::-1]]})

    await run(pool, portal)

    assert (WINNER, "B") in await stored(pool)


@pytest.mark.parametrize(
    "content", [b"", b"<html>not found</html>", workbook(row())[:-300]], ids=["empty", "html", "cut"]
)
async def test_a_file_that_cannot_be_read_fails_the_import(pool, portal, content):
    portal.files["q2.xlsx"] = content

    await assert_import_fails_and_keeps_the_data(pool, portal, match="2025-Q2: the file cannot be read")


async def test_a_fault_inside_the_library_is_a_failed_import(pool, portal, monkeypatch):
    class Panic(BaseException):
        pass

    class Workbook:
        @staticmethod
        def from_filelike(file):
            raise Panic("SECRET")

    monkeypatch.setattr(seap, "CalamineWorkbook", Workbook)

    with pytest.raises(ImportFailedError, match=r"2024-Q4: the file cannot be read \(Panic\)"):
        await run(pool, portal)


async def test_a_download_cut_short_fails_the_import(pool, portal):
    portal.sizes["q2.xlsx"] = len(portal.files["q2.xlsx"]) + 5

    await assert_import_fails_and_keeps_the_data(pool, portal, httpx.RemoteProtocolError, "q2.xlsx")


async def test_a_download_that_is_too_large_is_stopped(pool, portal, monkeypatch):
    sent = []

    async def endless():
        while True:
            sent.append(100)
            yield b"x" * 100

    portal.files["q2.xlsx"] = endless()
    monkeypatch.setattr(seap, "MAX_FILE_BYTES", 50_000)

    await assert_import_fails_and_keeps_the_data(pool, portal, match="q2.xlsx: more than 50000 bytes")

    assert sum(sent) == 50_100


LONG = {"Sheet": sheet(*(row(number=f"B{n}") for n in range(300)))}


@pytest.mark.parametrize(
    ("content", "limit", "value", "message"),
    [
        (xlsx(LONG), "MAX_UNPACKED_BYTES", 100_000, "bytes unpacked"),
        (ods(LONG), "MAX_UNPACKED_BYTES", 100_000, "bytes unpacked"),
        (xlsx({f"Sheet{n}": sheet(row()) for n in range(9)}), "MAX_MEMBERS", 10, "files in it"),
    ],
    ids=["xlsx", "ods", "members"],
)
async def test_a_file_that_unpacks_to_too_much_is_not_opened(pool, portal, monkeypatch, content, limit, value, message):
    portal.files["q1.xlsx"] = content
    # Between what the ordinary files of these tests have and what this one has.
    monkeypatch.setattr(seap, limit, value)
    opened = []
    original = seap.CalamineWorkbook

    class Workbook:
        @staticmethod
        def from_filelike(file):
            opened.append(len(file.getvalue()))
            return original.from_filelike(file)

    monkeypatch.setattr(seap, "CalamineWorkbook", Workbook)

    await assert_import_fails_and_keeps_the_data(pool, portal, match=f"2025-Q1: the file is too large: .* {message}")

    assert len(portal.files["q1.xlsx"]) not in opened


def with_false_sizes(content: bytes) -> bytes:
    """The same archive, compressed, whose directory says that each file in it has one byte."""
    packed = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(content)) as old, zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as new:
        for name in old.namelist():
            new.writestr(name, old.read(name))
        for member in new.infolist():
            member.file_size = 1
    return packed.getvalue()


@pytest.mark.parametrize("make", [xlsx, ods])
def test_the_unpacked_size_is_counted_and_not_believed(monkeypatch, make):
    content = with_false_sizes(make(LONG))
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        assert sum(member.file_size for member in archive.infolist()) < 10
    monkeypatch.setattr(seap, "MAX_UNPACKED_BYTES", 100_000)
    monkeypatch.setattr(seap, "CalamineWorkbook", None)

    with pytest.raises(ImportFailedError, match="2025-Q1: the file is too large: more than 100000 bytes unpacked"):
        seap._read(content, "2025-Q1")


def test_a_file_packed_in_a_way_that_cannot_be_counted_in_parts_is_refused():
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_BZIP2) as archive:
        archive.writestr("xl/workbook.xml", "x" * 1000)

    with pytest.raises(ImportFailedError, match="2025-Q1: the file is packed in an unknown way"):
        seap._read(packed.getvalue(), "2025-Q1")


async def test_a_broken_download_fails_the_import(pool, portal):
    async def broken():
        yield b"PK"
        raise httpx.ReadError("connection lost")

    portal.files["q2.xlsx"] = broken()

    await assert_import_fails_and_keeps_the_data(pool, portal, httpx.ReadError)


@pytest.mark.parametrize("target", ["https://evil.example/q1.xlsx", "http://data.gov.ro/q1.xlsx"])
async def test_refuses_addresses_elsewhere(pool, portal, target):
    portal.redirects["q1.xlsx"] = target
    with pytest.raises(ImportFailedError, match="not an HTTPS address on data.gov.ro"):
        await run(pool, portal)

    direct = Portal()
    direct.datasets["achizitii-publice-2025"][1]["url"] = target
    with pytest.raises(ImportFailedError, match="not an HTTPS address on data.gov.ro"):
        await run(pool, direct)

    assert target not in portal.requested + direct.requested


@pytest.mark.parametrize(
    ("name", "quarter"),
    [
        ("Contracte T IV", "2025-Q4"),
        ("Contracte T1 2025", "2025-Q1"),
        ("Contracte TII 2025", "2025-Q2"),
        ("Contracte T IV 2025", "2025-Q4"),
        ("contracte t.iii 2025", "2025-Q3"),
        (" Contracte publicate T III 2025", "2025-Q3"),
        ("Raport Contracte publicate T II 2025.", "2025-Q2"),
        ("Contracte  T 3  2025 ", "2025-Q3"),
        ("Date din modificare contract T I 2025", None),
        ("Date din modificare contracte T I 2025", None),
        ("Date din modificare contract publicate în SEAP TII 2025", None),
        ("Achiziții directe TIII 2025", None),
        ("Contracte T V 2025", None),
        ("Contracte T 5", None),
        ("Contracte 2025", None),
        # Not the year of the dataset: nobody can tell which of the two is wrong.
        ("Contracte T I 2024", None),
    ],
)
def test_the_quarter_of_a_file(name, quarter):
    assert seap._quarter(name, 2025) == quarter


async def test_the_newest_of_two_files_for_a_quarter_wins(pool, portal):
    portal.datasets["achizitii-publice-2025"] += [
        resource("Contracte T1 2025", "newer.xlsx", modified="2025-07-20T00:00:00"),
        resource("Contracte publicate T I 2025", "older.xlsx", modified=None, created="2025-07-04T00:00:00"),
    ]
    portal.files["newer.xlsx"] = workbook(row(number="NEW"))

    await run(pool, portal)

    assert portal.downloaded == ["q4.xlsx", "newer.xlsx", "q2.xlsx"]


async def test_a_quarter_that_is_missing_is_recorded(pool, portal, caplog):
    portal.datasets["achizitii-publice-2025"][1]["name"] = "Contracte primul trimestru"

    assert await run(pool, portal) == "2025-Q2"

    data = await imported(pool)
    assert (data["first_quarter"], data["last_quarter"], data["missing"]) == ("2024-Q4", "2025-Q2", ["2025-Q1"])
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any("2025-Q1" in text for text in warnings)
    assert any("1 files of contracts have a name whose quarter could not be read" in text for text in warnings)


def missing_warnings(caplog) -> list[str]:
    found = [record.getMessage() for record in caplog.records if "no complete file" in record.getMessage()]
    caplog.clear()
    return found


@pytest.mark.parametrize(
    ("today", "missing"),
    [
        (date(2025, 8, 13), []),
        # 45 days after the end of the quarter.
        (date(2025, 8, 14), ["2025-Q2"]),
        (date(2025, 12, 25), ["2025-Q2", "2025-Q3"]),
        (date(2026, 2, 13), ["2025-Q2", "2025-Q3"]),
        (date(2026, 2, 14), ["2025-Q2", "2025-Q3", "2025-Q4"]),
    ],
)
async def test_quarters_missing_at_the_end_are_recorded_once_they_are_expected(pool, portal, caplog, today, missing):
    del portal.datasets["achizitii-publice-2025"][2]

    assert await run(pool, portal, today=today) == "2025-Q1"

    assert (await imported(pool))["missing"] == missing
    warnings = missing_warnings(caplog)
    assert len(warnings) == bool(missing) and all(quarter in warnings[0] for quarter in missing)


async def test_a_gap_before_a_newer_quarter_is_missing_at_once(pool, portal):
    portal.datasets["achizitii-publice-2025"][2]["name"] = "Contracte TIII 2025"

    assert await run(pool, portal) == "2025-Q3"

    assert (await imported(pool))["missing"] == ["2025-Q2"]


async def test_a_year_without_a_dataset_is_missing(pool, portal, caplog):
    await run(pool, portal, today=date(2026, 12, 25))

    assert (await imported(pool))["missing"] == ["2025-Q3", "2025-Q4", "2026-Q1", "2026-Q2", "2026-Q3"]
    assert "2026-Q3" in missing_warnings(caplog)[0]


async def test_what_is_missing_is_kept_up_to_date_without_an_import(pool, portal, caplog):
    await run(pool, portal)
    assert (await imported(pool))["missing"] == [] and not missing_warnings(caplog)
    portal.requested.clear()

    for _ in range(2):
        assert await run(pool, portal, today=date(2025, 11, 20)) == "2025-Q2"
        assert (await imported(pool))["missing"] == ["2025-Q3"]
        assert "2025-Q3" in missing_warnings(caplog)[0]

    # The publisher takes away a file that made a quarter look incomplete, for example.
    await run(pool, portal)
    assert (await imported(pool))["missing"] == []
    assert portal.downloaded == []


@pytest.mark.parametrize(
    ("name", "missing"),
    [
        ("Contracte TII 2025 partea 2", ["2025-Q2"]),
        ("Raport contracte T1 (continuare)", ["2025-Q1"]),
        ("Contracte trim. II 2025", ["2025-Q2"]),
        ("Contracte trimestrul 2", ["2025-Q2"]),
        ("Lista contracte TII 2025 partea 2", ["2025-Q2"]),
        ("Anexa la contractele din T1 2025", ["2025-Q1"]),
        ("Contracte modificate TII 2025", ["2025-Q2"]),
        # Nobody can tell which quarter these are.
        ("Contracte partea 2", []),
        ("Contracte T I 2024", []),
        ("Contracte T IV 2025", []),
    ],
)
async def test_a_second_part_makes_its_quarter_incomplete(pool, portal, caplog, name, missing):
    portal.datasets["achizitii-publice-2025"].append(resource(name, "part.xlsx"))

    assert await run(pool, portal) == "2025-Q2"

    assert (await imported(pool))["missing"] == missing
    assert "1 files of contracts have a name whose quarter could not be read" in caplog.text
    assert "part.xlsx" not in portal.downloaded


async def test_a_newest_quarter_whose_name_cannot_be_read_is_missing(pool, portal):
    portal.datasets["achizitii-publice-2025"][2]["name"] = "Contracte trim. II 2025"

    assert await run(pool, portal) == "2025-Q1"

    assert (await imported(pool))["missing"] == ["2025-Q2"]


async def test_the_names_of_the_real_files_are_read_without_a_warning(pool, caplog):
    portal, files = Portal(), {}
    names = {
        2024: ["Raport Contracte publicate T II 2024", " Contracte publicate T III 2024", "Contracte T IV"],
        2025: ["Contracte T1 2025", "Contracte TII 2025", "Contracte TIII 2025", "Contracte T IV 2025"],
        2026: [
            "Contracte TI 2026",
            "Contracte TII 2026",
            "Contracte TIII 2026",
            "Date din modificare contract TI 2026",
            "Date din modificare contract publicate în SEAP TII 2026",
            "Date din modificare contracte T III 2026",
        ],
    }
    for year, listed in names.items():
        portal.datasets[f"achizitii-publice-{year}"] = [
            resource(name, f"{year}-{index}.xlsx") for index, name in enumerate(listed)
        ]
        files |= {f"{year}-{index}.xlsx": workbook(row(number=f"{year}-{index}")) for index in range(len(listed))}
    portal.files = files

    assert await run(pool, portal, today=date(2026, 12, 25)) == "2026-Q3"

    assert len(await stored(pool)) == 8 and (await imported(pool))["missing"] == []
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


async def test_the_first_quarter_can_be_missing_too(pool, portal):
    del portal.datasets["achizitii-publice-2024"]

    await run(pool, portal)

    data = await imported(pool)
    assert (data["first_quarter"], data["missing"]) == ("2025-Q1", ["2024-Q4"])


async def test_a_missing_quarter_that_appears_is_imported(pool, portal):
    entry = portal.datasets["achizitii-publice-2025"].pop(1)
    await run(pool, portal)
    portal.datasets["achizitii-publice-2025"].append(entry)

    await run(pool, portal)

    assert (await imported(pool))["missing"] == []
    assert len(await stored(pool)) == 3


async def test_a_newest_quarter_that_disappears_keeps_the_data(pool, portal):
    del portal.datasets["achizitii-publice-2025"][2]

    await assert_import_fails_and_keeps_the_data(pool, portal, match="2025-Q1.*2025-Q2", force=False)


@pytest.mark.parametrize("renamed", [None, "Contracte trim. I 2025"])
async def test_an_earlier_quarter_that_disappears_keeps_the_data(pool, portal, renamed):
    """Without its file, everything would be imported again and its contracts lost."""
    listed = portal.datasets["achizitii-publice-2025"]
    if renamed:
        listed[1]["name"] = renamed
    else:
        del listed[1]
    # Also when another file is new.
    listed.append(resource("Contracte T III 2025", "q3.xlsx"))
    portal.files["q3.xlsx"] = workbook(row(number="D"))

    await assert_import_fails_and_keeps_the_data(
        pool, portal, match="the contracts of 2025-Q1, imported before, .*--force", force=False
    )
    assert portal.downloaded == []

    assert await run(pool, portal, force=True) == "2025-Q3"
    assert [number for _, number in await stored(pool)] == ["A", "C", "D"]
    # It is no longer one that was imported before.
    assert await run(pool, portal) == "2025-Q3"


async def test_older_contracts_can_be_imported_by_hand(pool, portal):
    portal.files["q1.xlsx"] = workbook(*(row(number=f"B{n}") for n in range(10)))
    await run(pool, portal)
    del portal.datasets["achizitii-publice-2025"][2]

    assert await run(pool, portal, force=True) == "2025-Q1"


async def test_a_quarter_in_the_future_is_not_believed(pool, portal):
    portal.datasets["achizitii-publice-2025"].append(resource("Contracte T IV 2025", "future.xlsx"))

    assert await run(pool, portal) == "2025-Q2"


@pytest.mark.parametrize("publisher", [{"id": "00000000-0000-0000-0000-000000000000"}, None])
async def test_a_dataset_of_another_publisher_is_not_used(pool, portal, publisher):
    portal.publishers["achizitii-publice-2025"] = publisher

    assert await run(pool, portal) == "2024-Q4"
    assert portal.downloaded == ["q4.xlsx"]
    assert (await imported(pool))["missing"] == ["2025-Q1"]


async def test_fails_when_there_are_no_contracts_at_all(pool, portal):
    portal.datasets = {}

    with pytest.raises(ImportFailedError, match="no file"):
        await run(pool, portal)


async def test_a_portal_that_fails_is_not_a_missing_dataset(pool, portal):
    def failing(request):
        return httpx.Response(503) if request.url.params.get("id", "").endswith("2024") else portal(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await seap.import_latest(pool, client, today=TODAY)


async def test_the_same_files_are_not_imported_again(pool, portal):
    await run(pool, portal)
    portal.requested.clear()

    assert await run(pool, portal) == "2025-Q2"
    assert portal.downloaded == []

    await run(pool, portal, force=True)
    assert len(portal.downloaded) == 3


async def test_a_file_that_was_replaced_is_imported_again(pool, portal):
    await run(pool, portal)
    portal.datasets["achizitii-publice-2025"][1]["last_modified"] = "2025-07-30T00:00:00"
    portal.files["q1.xlsx"] = workbook(row(number="CHANGED"))

    await run(pool, portal)

    assert [number for _, number in await stored(pool)] == ["A", "C", "CHANGED"]
    assert await pool.fetchval("SELECT count(*) FROM seap_import") == 1


async def test_much_less_than_before_fails_the_import(pool, portal):
    first = Portal()
    first.files["q1.xlsx"] = workbook(*(row(number=f"B{n}") for n in range(8)))
    await run(pool, first)
    assert len(await stored(pool)) == 10
    first.files["q1.xlsx"] = workbook(*(row(number=f"B{n}") for n in range(6)))
    await run(pool, first, force=True)
    assert len(await stored(pool)) == 8

    portal.files["q1.xlsx"] = workbook(*(row(number=f"B{n}") for n in range(4)))
    with pytest.raises(ImportFailedError, match="too small: 6 contracts, previously 8"):
        await run(pool, portal, force=True)

    assert len(await stored(pool)) == 8


async def test_a_quarter_without_a_romanian_winner_fails_the_import(pool, portal):
    """More likely another way of writing the CUI than a quarter in which only foreign companies won."""
    portal.files["q1.xlsx"] = workbook(*(row(number=f"B{n}", winner="CIF: ROU14399840") for n in range(3)))

    await assert_import_fails_and_keeps_the_data(pool, portal, match="2025-Q1: no row has the CUI of a Romanian")


@pytest.mark.parametrize(("rows", "foreign", "fails"), [(100, 6, True), (100, 5, False), (99, 50, False)])
async def test_too_many_winners_that_are_not_recognised_fail_the_import(pool, portal, rows, foreign, fails):
    winners = ["CIF: ROU14399840"] * foreign + [WINNER] * (rows - foreign)
    portal.files["q1.xlsx"] = workbook(*(row(number=f"B{n}", winner=winner) for n, winner in enumerate(winners)))

    if fails:
        await assert_import_fails_and_keeps_the_data(pool, portal, match="2025-Q1: 6 of 100 rows have no CUI")
    else:
        await run(pool, portal)


async def test_a_cancelled_import_keeps_the_data_and_blocks_a_second_one(pool, portal):
    await run(pool, Portal())
    before = await stored(pool)
    started = asyncio.Event()

    async def hanging():
        yield b"PK"
        started.set()
        await asyncio.Event().wait()

    portal.files["q2.xlsx"] = hanging()
    first = asyncio.create_task(run(pool, portal, force=True))
    await asyncio.wait_for(started.wait(), 5)

    second = Portal()
    with pytest.raises(ImportRunningError, match="another import of public contracts is running"):
        await run(pool, second, force=True)
    assert second.requested == []

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await stored(pool) == before
    await run(pool, Portal(), force=True)


async def test_the_registry_can_be_imported_at_the_same_time(pool, portal):
    async with pool.acquire() as other, other.transaction():
        await other.execute("SELECT pg_advisory_xact_lock($1)", onrc._IMPORT_LOCK)

        assert await run(pool, portal) == "2025-Q2"


async def test_the_old_contracts_can_be_read_during_an_import_and_the_tables_checked(pool, portal, monkeypatch):
    await run(pool, Portal())
    seen = []
    replace = seap._replace

    async def slow(connection):
        count = await replace(connection)
        seen.extend(await asyncio.wait_for(stored(pool), 5))
        await asyncio.wait_for(db.init_schema(pool), 5)
        return count

    monkeypatch.setattr(seap, "_replace", slow)
    portal.files["q1.xlsx"] = workbook(row(number="NEW"))

    await run(pool, portal, force=True)

    assert [number for _, number in seen] == ["A", "B", "C"]


async def test_files_are_read_one_at_a_time_outside_the_event_loop(pool, portal, monkeypatch):
    read, events = seap._read, []

    def recorded(content, quarter):
        assert threading.current_thread() is not threading.main_thread()
        events.append((quarter, len(portal.downloaded)))
        return read(content, quarter)

    monkeypatch.setattr(seap, "_read", recorded)

    await run(pool, portal)

    assert events == [("2024-Q4", 1), ("2025-Q1", 2), ("2025-Q2", 3)]


async def test_the_contracts_of_a_company_are_found_by_an_index(pool):
    assert await pool.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname = 'seap_contract_cui_idx'")


# --- The contracts of a company ---


async def test_nothing_imported_is_a_failure_and_not_a_clean_result(pool, caplog):
    result = await seap.fetch_contracts(pool, WINNER, TODAY)

    assert (result.source, result.status, result.facts, result.awards) == ("contracts", "failed", [], None)
    assert "contracts fetch failed" in caplog.text


async def test_a_company_without_contracts(pool, portal):
    await run(pool, portal)

    result = await seap.fetch_contracts(pool, OTHER_WINNER, TODAY)

    assert (result.status, result.partial, result.facts) == ("not_found", False, [])
    assert result.url == "https://data.gov.ro/dataset/achizitii-publice-2025"
    assert result.retrieved_at == (await imported(pool))["imported_at"] and result.as_of == date(2025, 6, 30)
    awards = result.awards
    assert (awards.contracts, awards.frameworks, awards.call_offs, awards.buyers, awards.newest) == (0, 0, 0, 0, [])
    assert (awards.since, awards.until, awards.missing) == ("2024-Q4", "2025-Q2", [])


async def test_the_contracts_of_a_company_are_counted_by_kind_and_the_newest_come_first(pool, portal):
    portal.files["q1.xlsx"] = workbook(
        row(number="1", signed=date(2025, 1, 5), value=7),
        row(number="2", signed=date(2025, 3, 5), kind="Cu acord cadru", value=900),
        row(number="3", signed=date(2025, 3, 9), kind="Cu acord cadru subsecvent", value="", buyer="ORAȘUL EXEMPLU"),
        row(number="4", signed=date(2025, 3, 8), kind="Cu acord cadru subsecvent", buyer_cui=4267118),
        # A typing error: it must not stand for the newest.
        row(number="5", signed=date(2205, 1, 1)),
        row(number="6", winner=OTHER_WINNER, buyer="SECRET"),
    )
    portal.files["q4.xlsx"] = portal.files["q2.xlsx"] = workbook(row(number="1", signed=date(2025, 1, 5), value=7))
    await run(pool, portal)

    result = await seap.fetch_contracts(pool, WINNER, TODAY)

    assert (result.status, result.partial, result.facts) == ("ok", False, [])
    awards = result.awards
    assert (awards.contracts, awards.frameworks, awards.call_offs, awards.buyers) == (2, 1, 2, 2)
    assert awards.newest == [
        Award("ORAȘUL EXEMPLU", date(2025, 3, 9), None, "RON", "call_off", None),
        Award("COMUNA EXEMPLU", date(2025, 3, 8), 1000, "RON", "call_off", None),
        Award("COMUNA EXEMPLU", date(2025, 3, 5), 900, "RON", "framework", None),
        Award("COMUNA EXEMPLU", date(2025, 1, 5), 7, "RON", "contract", None),
        Award("COMUNA EXEMPLU", date(2205, 1, 1), 1000, "RON", "contract", None),
    ]


async def test_at_most_ten_contracts_are_listed_and_the_names_of_buyers_are_cut(pool, portal):
    portal.files["q1.xlsx"] = workbook(*(row(number=f"B{n}", buyer="W" * 5000) for n in range(200)))
    await run(pool, portal)

    awards = (await seap.fetch_contracts(pool, WINNER, TODAY)).awards

    assert (awards.contracts, len(awards.newest)) == (202, 10)
    assert max(len(award.buyer) for award in awards.newest) == 300


@pytest.mark.parametrize(
    ("today", "missing"),
    [
        (TODAY, []),
        (date(2025, 11, 13), []),
        # The import has not been able to look again since.
        (date(2025, 11, 14), ["2025-Q3"]),
        (date(2026, 2, 14), ["2025-Q3", "2025-Q4"]),
    ],
)
async def test_quarters_that_are_missing_by_now_are_worked_out_on_reading(pool, portal, today, missing):
    await run(pool, portal)
    assert (await imported(pool))["missing"] == []

    for cui, status in ((WINNER, "ok"), (OTHER_WINNER, "not_found")):
        result = await seap.fetch_contracts(pool, cui, today)
        assert (result.status, result.partial, result.awards.missing) == (status, bool(missing), missing)


async def test_quarters_that_the_import_found_missing_are_named_once(pool, portal):
    del portal.datasets["achizitii-publice-2025"][1]
    await run(pool, portal, today=date(2025, 11, 20))
    assert (await imported(pool))["missing"] == ["2025-Q1", "2025-Q3"]

    result = await seap.fetch_contracts(pool, WINNER, date(2025, 11, 20))

    assert result.partial and result.awards.missing == ["2025-Q1", "2025-Q3"]


async def test_only_the_first_import_drops_stored_reports_and_only_those_that_lacked_it(pool, portal):
    stored_reports = {
        1: '{"results": [{"source": "contracts", "status": "failed"}]}',
        2: '{"results": [{"source": "contracts", "status": "not_found"}, {"source": "tenders", "status": "failed"}]}',
        3: '{"results": [{"source": "vies", "status": "failed"}]}',
    }

    async def cached() -> list[int]:
        return [line["cui"] for line in await pool.fetch("SELECT cui FROM report_cache ORDER BY cui")]

    for cui, text in stored_reports.items():
        await db.save_report(pool, cui, "en", text, datetime(2025, 8, 1, tzinfo=UTC))

    await run(pool, portal)
    assert await cached() == [2, 3]

    # The contracts were there by now, so such a report failed for another reason.
    await db.save_report(pool, 1, "en", stored_reports[1], datetime(2025, 8, 1, tzinfo=UTC))
    await run(pool, portal, force=True)
    assert await cached() == [1, 2, 3]
