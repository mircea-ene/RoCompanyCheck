import asyncio
import logging
import threading
from datetime import UTC, date, datetime, time
from time import monotonic

import httpx
import pytest
from sheets import xlsx
from test_onrc import in_pieces

from company_check import db
from company_check.models import Project, SourceResult
from company_check.names import search_name
from company_check.sources import funds, onrc
from company_check.sources.common import ImportFailedError, ImportRunningError

OWN, OTHER = 14399840, 1590082
NAME = "EXEMPLU PROIECTE SRL"
STARTED = date(2019, 2, 3)
CUT_OFF, UPLOADED = date(2025, 8, 31), "2026-07-02T09:00:00"
PUBLISHER = {"id": "628181ce-cb3a-491a-babc-6bd75ed8b2d8"}
FILES = "https://data.gov.ro/dataset/x/resource/"
HEADER = [
    "Nr. crt.",
    "Cod SMIS",
    "Titlu proiect",
    "Denumire beneficiar",
    "Rezumat proiect",
    "Data de începere a proiectului",
    "Tip beneficiar",
    "Valoarea ELIGIBILĂ a proiectului (LEI)",
    "",
    "Total valoare proiect",
    "Stadiu proiect \n(în implementare/ reziliat/ finalizat)",
]
SUBHEADER = ["", "", "", "", "", "", "", "Finanțare acordată ", "Cheltuieli neeligibile", "", ""]
ENGLISH = [
    "No.",
    "SMIS Code",
    "Project title",
    "Beneficiary name",
    "Summary",
    "Start date",
    "Type",
    "Eligible value",
    "",
    "Total project value",
    "Project status",
]


def row(
    beneficiary: object = NAME,
    code: object = 101,
    title: object = "Proiect de test",
    value: object = 1000,
    stage: object = "Finalizat",
    started: object = STARTED,
) -> list:
    return [1, code, title, beneficiary, "Rezumat", started, "Privat", 77, 5, value, stage]


def rest(value: object = 55) -> list:
    """A further row of the project above it."""
    return ["", "", "", "", "", "", "", 7, 5, value, ""]


def sheet(*rows: list, above: int = 5) -> list[list]:
    titles = [["LISTA PROIECTELOR CONTRACTATE"], *([] for _ in range(above - 1))][:above]
    return [*titles, HEADER, SUBHEADER, ENGLISH, *rows]


def workbook(*rows: list, above: int = 5) -> bytes:
    return xlsx({"Sheet1": sheet(*rows, above=above)})


def resource(name: str, file: str, created: str = UPLOADED, modified: str | None = None) -> dict:
    return {"id": file, "name": name, "url": FILES + file, "last_modified": modified, "created": created}


class Portal:
    """A fake data.gov.ro with one file for each programme. Records the requested URLs."""

    def __init__(self) -> None:
        self.resources = [
            resource(f"{programme} - Lista proiectelor contractate la 31 august 2025", f"{programme}.xlsx")
            for programme in funds.PROGRAMMES
        ]
        self.files: dict[str, object] = {
            f"{programme}.xlsx": workbook(row(code=100 + number, title=f"Proiect {programme}"))
            for number, programme in enumerate(funds.PROGRAMMES)
        }
        self.organization: dict | None = PUBLISHER
        self.statuses: dict[str, int] = {}
        self.requested: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requested.append(str(request.url))
        if request.url.path == "/api/3/action/package_show":
            assert request.url.params["id"] == "proiecte-contractate"
            result = {"name": "x", "organization": self.organization, "resources": self.resources}
            return httpx.Response(200, json={"success": True, "result": result})
        name = request.url.path.rpartition("/")[2]
        if name in self.statuses:
            return httpx.Response(self.statuses[name])
        content = self.files[name]
        return httpx.Response(200, content=in_pieces(content) if isinstance(content, bytes) else content)

    @property
    def downloaded(self) -> list[str]:
        return [url.rpartition("/")[2] for url in self.requested if url.startswith(FILES)]

    def only(self, *rows: list, programme: str = "POR") -> None:
        """One programme with these rows. The other files have projects of nobody in the registry."""
        self.files = {name: workbook(row("COMUNA EXEMPLU")) for name in self.files}
        self.files[f"{programme}.xlsx"] = workbook(*rows)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self), follow_redirects=True)


@pytest.fixture
def portal():
    return Portal()


async def register(pool, *companies: tuple[int, str], file_date: date = date(2026, 12, 3)) -> None:
    """Make these the companies of the imported registry."""
    await pool.execute("DELETE FROM onrc_name; DELETE FROM onrc_import")
    names = [(cui, name, f" {search_name(name)} ", False) for cui, name in companies]
    await pool.executemany("INSERT INTO onrc_name VALUES ($1, $2, $3, $4)", names)
    await pool.execute("INSERT INTO onrc_import VALUES ($1, 'https://data.gov.ro/dataset/x', now())", file_date)


@pytest.fixture
async def registered(pool):
    await register(pool, (OWN, NAME), (OTHER, "ALTA COMPANIE SA"))
    return pool


async def run(pool, portal: Portal, **kwargs) -> date:
    async with portal.client() as client:
        return await funds.import_latest(pool, client, **kwargs)


async def stored(pool, columns="programme, title") -> list[tuple]:
    return [tuple(line) for line in await pool.fetch(f"SELECT {columns} FROM eu_project ORDER BY programme, title")]


async def imported(pool) -> dict[str, date | None]:
    return dict(await pool.fetch("SELECT programme, file_date FROM eu_project_import"))


# --- Which files ---


async def test_the_newest_file_of_each_programme_is_chosen_by_its_upload(registered, portal):
    portal.resources += [
        # A later date in the name, and one that had not come yet when the file was uploaded.
        resource("POR - Lista proiectelor contractate la 31 decembrie 2027", "old.xlsx", created="2024-09-16T10:00:00"),
        resource("", "nameless.xlsx", created="2026-08-01T00:00:00"),
        resource("PTJ - Lista proiectelor contractate la 31 august 2025", "other.xlsx", created="2026-08-01T00:00:00"),
    ]

    assert await run(registered, portal) == CUT_OFF

    assert sorted(portal.downloaded) == sorted(f"{programme}.xlsx" for programme in funds.PROGRAMMES)
    assert await imported(registered) == dict.fromkeys(funds.PROGRAMMES, CUT_OFF)


@pytest.mark.parametrize(
    ("name", "programme"),
    [
        ("POR -Lista proiectelor contractate la 31 august 2025", "POR"),
        ("POIM - Lista proiectelor contractatela 31 august 2025", "POIM"),
        ("POCU – Lista proiectelor contractate la 31 decembrie 2022.xlsx", "POCU"),
        ("POAD - Lista proiectelor contractate - februarie 2023", "POAD"),
        (" poc_Lista proiecte contractate", "POC"),
        ("Lista proiectelor contractate POCA", "POCA"),
        ("", None),
        ("PORT - Lista proiectelor contractate", None),
        ("POR și POC - Lista proiectelor contractate", None),
        ("POR - Lista plăților", None),
    ],
)
def test_the_programme_of_a_file(name, programme):
    assert funds._programme(name) == programme


@pytest.mark.parametrize(
    ("name", "created", "expected"),
    [
        ("POR - Lista la 31 august 2025", "2026-07-02T09:00:00", date(2025, 8, 31)),
        ("POR - Listala 31 august 2025.xlsx", "2026-07-02T09:00:00", date(2025, 8, 31)),
        ("POR - Lista la 30.06.2025", "2026-07-02T09:00:00", date(2025, 6, 30)),
        # Uploaded before that date.
        ("POCA - Lista la 31 decembrie 2024", "2024-09-16T10:00:00", date(2024, 9, 16)),
        # No day, or none that exists.
        ("POAD - Lista - februarie 2023", "2023-04-01T10:00:00", date(2023, 4, 1)),
        ("POAD - Lista la 31 februarie 2023", "2023-04-01T10:00:00", date(2023, 4, 1)),
    ],
)
def test_the_date_of_a_file_is_never_after_its_upload(name, created, expected):
    assert funds._file_date(name, created) == expected


async def test_each_programme_keeps_its_own_date(registered, portal):
    portal.resources[4] = resource(
        "POCA - Lista proiectelor contractate la 31 decembrie 2024", "POCA.xlsx", "2024-09-16"
    )

    assert await run(registered, portal) == CUT_OFF

    assert (await imported(registered))["POCA"] == date(2024, 9, 16)


@pytest.mark.parametrize(("created", "warned"), [("2026-08-01T00:00:00", True), ("2026-06-30T00:00:00", False)])
async def test_a_newer_file_with_a_name_that_is_not_recognised_is_warned_of(
    registered, portal, caplog, created, warned
):
    portal.resources.append(resource("SECRET list", "x.xlsx", created=created))

    await run(registered, portal)

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any(text.startswith("1 files newer than the lists used") for text in warnings) == warned
    assert "SECRET" not in caplog.text


@pytest.mark.parametrize("organization", [{"id": "00000000-0000-0000-0000-000000000000"}, None])
async def test_a_dataset_of_another_publisher_is_not_used(registered, portal, organization):
    portal.organization = organization

    with pytest.raises(ImportFailedError, match="no list of EU-funded projects found"):
        await run(registered, portal)
    assert portal.downloaded == []


# --- What is read ---


@pytest.mark.parametrize("above", [0, 4, 5, 6])
async def test_the_header_is_found_below_the_title_rows(registered, portal, above):
    portal.files["POR.xlsx"] = workbook(row(title="Găsit"), above=above)

    await run(registered, portal)

    assert ("POR", "Găsit") in await stored(registered)


async def test_a_project_is_stored_with_what_the_file_says_of_it(registered, portal):
    portal.only(row(value=1000.5, title=" Un  proiect \n de test "))

    await run(registered, portal)

    columns = "search, form, programme, title, value, stage, started"
    assert await stored(registered, columns) == [
        (" EXEMPLU PROIECTE ", "SRL", "POR", "Un proiect de test", 1001, "finished", STARTED)
    ]


async def test_columns_with_other_words_and_other_places(registered, portal):
    header = ["Titlu proiect", "cod My SMIS/ID IMM", "Nume beneficiar", "Total valoare proiect ", "Stadiu proiect: x"]
    portal.files["POIM.xlsx"] = xlsx({"Contracte": [[], header, ["Pod", 7, NAME, 12, "Proiect nefinalizat"]]})

    await run(registered, portal)

    assert ("POIM", "Pod", 12, "unfinished", None) in await stored(
        registered, "programme, title, value, stage, started"
    )


async def test_partners_and_the_kind_of_beneficiary_are_not_the_beneficiary(registered, portal):
    header = ["Tip beneficiar", "Denumire parteneri", *HEADER]
    rows = [[NAME, NAME, *row("COMUNA EXEMPLU", title="Al comunei")], ["x", "y", *row(title="Al companiei")]]
    portal.files["POCA.xlsx"] = xlsx({"Sheet1": [header, *rows]})

    await run(registered, portal)

    assert [title for programme, title in await stored(registered) if programme == "POCA"] == ["Al companiei"]


async def test_the_leader_is_taken_out_of_a_cell_with_the_partners(registered, portal):
    header = [cell.replace("beneficiar", "beneficiar: Lider parteneriat/Parteneri") for cell in HEADER]
    # This programme publishes no total value.
    header[9] = ""
    rows = [
        row(f"L: {NAME} CUI {OWN} ; PARTENERI:- 1-ALTA COMPANIE SA", title="Lider"),
        row(f"L: ALTA COMPANIE SA CUI {OTHER} ; PARTENERI:- 1-{NAME}", title="Partener"),
        row(f"L: {NAME} ; PARTENERI:-", code=5, title="Fără CUI"),
    ]
    portal.files["POCU.xlsx"] = xlsx({"Sheet1": [header, *rows]})

    await run(registered, portal)

    assert [line for line in await stored(registered, "programme, title, search, value") if line[0] == "POCU"] == [
        ("POCU", "Fără CUI", " EXEMPLU PROIECTE ", None),
        ("POCU", "Lider", " EXEMPLU PROIECTE ", None),
        ("POCU", "Partener", " ALTA COMPANIE ", None),
    ]


@pytest.mark.parametrize(
    "cell",
    [f"L: {NAME}", f"L: {NAME} CUI {OWN}", f"L : {NAME} CUI {OWN}; Parteneri -", f"L: {NAME}; Parteneri -"],
)
async def test_the_leader_is_taken_out_of_a_cell_without_partners(registered, portal, cell):
    portal.only(row(cell), programme="POCU")

    await run(registered, portal)

    assert await stored(registered, "search, form") == [(" EXEMPLU PROIECTE ", "SRL")]


async def test_a_sheet_without_a_header_is_not_read(registered, portal):
    portal.files["POR.xlsx"] = xlsx({"Sheet1": sheet(row(title="Bun")), "Sheet2": [row(title="Rău")] * 30, "Gol": []})

    await run(registered, portal)

    assert [title for programme, title in await stored(registered) if programme == "POR"] == ["Bun"]


@pytest.mark.parametrize("value", ["", "mult", 0, -5, 1e30, "1.000"])
async def test_a_value_that_is_missing_or_unreadable_stays_unknown(registered, portal, value):
    """Never zero, and never the eligible value in its place."""
    portal.only(row(value=value))

    await run(registered, portal)

    assert await stored(registered, "value") == [(None,)]


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        (STARTED, STARTED),
        ("03.02.2019", STARTED),
        ("3/2/2019", STARTED),
        (" 03,02,2019 ", STARTED),
        (datetime(2019, 2, 3, 5), STARTED),
        ("31.02.2019", None),
        ("la semnare", None),
        (time(0, 0), None),
        ("", None),
        (43.5, None),
    ],
)
def test_the_day_a_project_starts(written, expected):
    assert funds._started(written) == expected


@pytest.mark.parametrize(
    ("written", "stage"),
    [
        ("Finalizat", "finished"),
        ("Proiect finalizat", "finished"),
        ("fINALIZAT", "finished"),
        ("nefinalizat", "unfinished"),
        ("Proiect nefinalizat pt finantare din PS- buget de stat", "unfinished"),
        ("în implementare", "running"),
        ("In curs de implementare (Instr. 1)", "running"),
        ("REZILIAT", "terminated"),
        ("Proiect reziliat/încetat cu acordul părților/revocat", "terminated"),
        ("in curs de reziliere", "terminating"),
        ("In proces de reziliere", "terminating"),
        ("etapizat", "phased"),
        ("Proiect nemajor etapizabil în PDD", "phased"),
        ("Finalizat Faza 1 /Faza 2 - In contractare (etapizat)", "phased"),
        ("nefunctional", "nonfunctional"),
        ("Cu cerere suspendata", "unknown"),
        ("", "unknown"),
        (12.5, "unknown"),
    ],
)
def test_the_stage_of_a_project(written, stage):
    assert funds._stage(written) == stage


async def test_one_project_is_counted_once(registered, portal):
    portal.only(
        row(code=101, title="Unu", value=5),
        rest(900),
        # The same code again, also when the sheet has a text and not a number.
        row(code="101", title="Unu", value=9, stage="Reziliat"),
        row(code=101, title="Unu", value="", stage="Finalizat"),
        # Without a code, the title tells projects apart.
        row(code="", title="Doi"),
        row(code="", title="DOI "),
        row(code="", title="Trei"),
        # One code can have several beneficiaries.
        row("ALTA COMPANIE SA", code=101, title="Unu"),
    )

    await run(registered, portal)

    found = [tuple(line) for line in await registered.fetch("SELECT search, title, value, stage FROM eu_project")]
    assert sorted(found) == [
        (" ALTA COMPANIE ", "Unu", 1000, "finished"),
        (" EXEMPLU PROIECTE ", "Doi", 1000, "finished"),
        (" EXEMPLU PROIECTE ", "Trei", 1000, "finished"),
        (" EXEMPLU PROIECTE ", "Unu", 9, "terminated"),
    ]


async def test_only_companies_in_the_registry_are_stored_and_no_name_is_logged(registered, portal, caplog):
    """The others can be people."""
    caplog.set_level(logging.DEBUG)
    portal.only(
        row(code=1),
        row("PERSOANA SECRETA", code=2, title="SECRET"),
        row("PERSOANA SECRETA PFA", code=3),
        row("II PERSOANA SECRETA", code=4),
        row("EXEMPLU  Proiecte S.R.L.", code=5, title="Altul"),
        row("EXEMPLU PROIECTE DOI SRL", code=6),
    )

    await run(registered, portal)

    assert await stored(registered, "search, title") == [
        (" EXEMPLU PROIECTE ", "Altul"),
        (" EXEMPLU PROIECTE ", "Proiect de test"),
    ]
    assert "SECRET" not in caplog.text and "EXEMPLU" not in caplog.text
    assert "POR: 4 projects read" in caplog.text


# --- When a file or the registry is not there ---


@pytest.mark.parametrize("names", [False, True], ids=["nothing", "an import from before the names"])
async def test_without_the_registry_nothing_is_stored(pool, portal, names):
    if names:
        await register(pool)

    with pytest.raises(funds.RegistryMissingError, match="registry must be imported first.*import-onrc"):
        await run(pool, portal)

    assert await stored(pool) == [] and await imported(pool) == {} and portal.requested == []


@pytest.mark.parametrize(
    "break_it",
    [
        lambda portal: portal.files.update({"POAT.xlsx": b"<html>"}),
        lambda portal: portal.files.update({"POAT.xlsx": xlsx({"Sheet1": [["Titlu proiect", "Altceva"]] * 9})}),
        lambda portal: portal.files.update({"POAT.xlsx": xlsx({"Sheet1": sheet()})}),
        lambda portal: portal.statuses.update({"POAT.xlsx": 404}),
        lambda portal: portal.resources.pop(funds.PROGRAMMES.index("POAT")),
    ],
    ids=["unreadable", "columns", "empty", "gone", "no file"],
)
async def test_a_programme_without_a_readable_file_is_named_and_the_others_are_imported(
    registered, portal, caplog, break_it
):
    break_it(portal)

    await run(registered, portal)

    assert {programme for programme, _ in await stored(registered)} == set(funds.PROGRAMMES) - {"POAT"}
    assert (await imported(registered)).get("POAT") is None
    assert "no readable list of projects for POAT" in caplog.text
    result = await funds.fetch_projects(registered, OWN, NAME)
    assert (result.status, result.partial, result.projects.missing) == ("ok", True, ["POAT"])
    assert set(result.projects.programmes) == set(funds.PROGRAMMES) - {"POAT"}
    # A file that cannot be read is not downloaded each day.
    portal.requested.clear()
    await run(registered, portal)
    assert portal.downloaded == []


async def test_a_file_that_was_readable_before_keeps_the_old_data(registered, portal):
    await run(registered, portal)
    before = await stored(registered)
    portal.files["POAT.xlsx"] = b"<html>"
    portal.resources[funds.PROGRAMMES.index("POAT")]["last_modified"] = "2026-08-01T00:00:00"

    with pytest.raises(ImportFailedError, match="POAT.*--force"):
        await run(registered, portal)
    assert await stored(registered) == before

    await run(registered, portal, force=True)
    assert (await imported(registered))["POAT"] is None


async def test_force_goes_on_without_a_list_that_had_most_projects(registered, portal):
    portal.only(*(row(code=n) for n in range(10)))
    portal.files["POC.xlsx"] = workbook(row(title="Rămas"), row(code=2))
    await run(registered, portal)
    portal.files["POR.xlsx"] = b"<html>"

    with pytest.raises(ImportFailedError, match="POR.*--force"):
        # The change of the file is what starts an import that is not forced.
        portal.resources[funds.PROGRAMMES.index("POR")]["last_modified"] = "2026-08-01T00:00:00"
        await run(registered, portal)
    await run(registered, portal, force=True)

    assert {programme for programme, _ in await stored(registered)} == {"POC"}


async def test_no_readable_file_at_all_fails(registered, portal):
    portal.files = dict.fromkeys(portal.files, b"<html>")

    with pytest.raises(ImportFailedError, match="none of the lists"):
        await run(registered, portal)


async def test_no_known_beneficiary_at_all_fails(registered, portal):
    portal.only(row("COMUNA EXEMPLU"))

    with pytest.raises(ImportFailedError, match="no beneficiary"):
        await run(registered, portal)


@pytest.mark.parametrize("status", [503, 429])
async def test_a_portal_that_is_busy_fails_the_import_to_try_again(registered, portal, status):
    portal.statuses["POR.xlsx"] = status

    with pytest.raises(httpx.HTTPStatusError):
        await run(registered, portal)
    assert await imported(registered) == {}


async def test_a_file_that_is_too_large_is_not_opened(registered, portal, monkeypatch):
    portal.files["POR.xlsx"] = workbook(*(row(code=n) for n in range(400)))
    monkeypatch.setattr(funds, "MAX_UNPACKED_BYTES", 60_000)

    await run(registered, portal)
    assert (await imported(registered))["POR"] is None

    monkeypatch.setattr(funds, "MAX_FILE_BYTES", 10)
    with pytest.raises(ImportFailedError, match="none of the lists"):
        await run(registered, portal, force=True)


async def test_a_fault_inside_the_library_does_not_stop_the_bot(registered, portal, monkeypatch, caplog):
    class Panic(BaseException):
        pass

    class Workbook:
        @staticmethod
        def from_filelike(file):
            raise Panic("SECRET")

    monkeypatch.setattr(funds, "CalamineWorkbook", Workbook)

    with pytest.raises(ImportFailedError):
        await run(registered, portal)
    assert "(Panic)" in caplog.text and "SECRET" not in caplog.text


# --- Again ---


async def test_the_same_files_are_not_imported_again(registered, portal):
    await run(registered, portal)
    portal.requested.clear()

    assert await run(registered, portal) == CUT_OFF
    assert portal.downloaded == []

    await run(registered, portal, force=True)
    assert len(portal.downloaded) == 7


async def test_a_newer_file_or_a_newer_registry_is_imported(registered, portal):
    await run(registered, portal)
    portal.resources.append(
        resource("POR - Lista proiectelor contractate la 31 octombrie 2026", "new.xlsx", created="2026-11-20T00:00:00")
    )
    portal.files["new.xlsx"] = workbook(row(title="Nou"), row("COMPANIE NOUA SRL", title="Al alteia"))

    assert await run(registered, portal) == date(2026, 10, 31)
    assert [title for programme, title in await stored(registered) if programme == "POR"] == ["Nou"]

    # Its names decide what is stored.
    names = ((OWN, NAME), (OTHER, "ALTA COMPANIE SA"), (3, "COMPANIE NOUA SRL"))
    await register(registered, *names, file_date=date(2027, 1, 5))
    await run(registered, portal)
    assert [title for programme, title in await stored(registered) if programme == "POR"] == ["Al alteia", "Nou"]


async def test_much_less_than_before_fails_the_import(registered, portal):
    portal.only(*(row(code=n) for n in range(10)))
    await run(registered, portal)
    portal.only(*(row(code=n) for n in range(8)))
    await run(registered, portal, force=True)
    portal.only(*(row(code=n) for n in range(6)))

    with pytest.raises(ImportFailedError, match="too small: 6 projects, previously 8"):
        await run(registered, portal, force=True)

    assert len(await stored(registered)) == 8


async def test_a_cancelled_import_keeps_the_data_and_blocks_a_second_one(registered, portal):
    await run(registered, Portal())
    before = await stored(registered)
    started = asyncio.Event()

    async def hanging():
        yield b"PK"
        started.set()
        await asyncio.Event().wait()

    portal.files["POR.xlsx"] = hanging()
    first = asyncio.create_task(run(registered, portal, force=True))
    await asyncio.wait_for(started.wait(), 5)

    with pytest.raises(ImportRunningError, match="another import of EU-funded projects is running"):
        await run(registered, Portal(), force=True)
    # The registry can put new names in the place of the old ones meanwhile.
    async with registered.acquire() as other, other.transaction():
        await asyncio.wait_for(other.execute("LOCK TABLE onrc_name IN ACCESS EXCLUSIVE MODE"), 5)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await stored(registered) == before


async def test_the_other_datasets_can_be_imported_at_the_same_time(registered, portal):
    async with registered.acquire() as other, other.transaction():
        for lock in (onrc._IMPORT_LOCK, 7_301_003):
            await other.execute("SELECT pg_advisory_xact_lock($1)", lock)

        await run(registered, portal)


async def test_init_schema_does_not_wait_for_an_import(registered, portal, monkeypatch):
    """The bot can restart meanwhile."""
    replace, seen = funds._replace, []

    async def slow(connection, projects):
        count = await replace(connection, projects)
        # The tables are written, and the locks are held until the commit.
        await asyncio.wait_for(db.init_schema(registered), 5)
        seen.append(count)
        return count

    monkeypatch.setattr(funds, "_replace", slow)

    await run(registered, portal)

    assert seen == [7]


async def test_files_are_read_outside_the_event_loop(registered, portal, monkeypatch):
    read = funds._read

    def recorded(content, programme):
        assert threading.current_thread() is not threading.main_thread()
        return read(content, programme)

    monkeypatch.setattr(funds, "_read", recorded)
    await run(registered, portal)
    assert len(await stored(registered)) == 7


async def test_the_projects_of_a_company_are_found_by_an_index(pool):
    assert await pool.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname = 'eu_project_search_idx'")


async def test_only_the_first_import_drops_stored_reports_and_only_those_that_lacked_it(registered, portal):
    reports = {
        1: '{"results": [{"source": "eu_funds", "status": "failed"}]}',
        2: '{"results": [{"source": "eu_funds", "status": "not_found"}, {"source": "contracts", "status": "failed"}]}',
        3: '{"results": [{"source": "vies", "status": "failed"}]}',
    }

    async def cached() -> list[int]:
        return [line["cui"] for line in await registered.fetch("SELECT cui FROM report_cache ORDER BY cui")]

    for cui, text in reports.items():
        await db.save_report(registered, cui, "en", text, datetime(2026, 8, 1, tzinfo=UTC))

    await run(registered, portal)
    assert await cached() == [2, 3]

    await db.save_report(registered, 1, "en", reports[1], datetime(2026, 8, 1, tzinfo=UTC))
    await run(registered, portal, force=True)
    assert await cached() == [1, 2, 3]


# --- The projects of a company ---


async def test_nothing_imported_is_a_failure_and_not_a_clean_result(registered, caplog):
    result = await funds.fetch_projects(registered, OWN, NAME)

    assert (result.source, result.status, result.projects) == ("eu_funds", "failed", None)
    assert "eu_funds fetch failed" in caplog.text


async def test_the_projects_of_a_company(registered, portal):
    portal.only(
        row(code=1, title="Vechi", started=date(2017, 1, 1)),
        row(code=2, title="Fără dată", started="", value=""),
        row(code=3, title="Nou", started=date(2021, 1, 1), stage="Reziliat", value=7),
        # A typing error: it must not stand for the newest.
        row(code=4, title="Greșit", started=date(2205, 1, 1)),
        row("ALTA COMPANIE SA", code=5, title="Altcuiva"),
    )
    await run(registered, portal)

    # However ANAF writes the name.
    result = await funds.fetch_projects(registered, OWN, "S.C. Exemplu Proiecte S.R.L.")

    assert (result.source, result.status, result.partial, result.facts) == ("eu_funds", "ok", False, [])
    assert result.url == "https://data.gov.ro/dataset/proiecte-contractate" and result.retrieved_at
    assert result.projects.total == 4 and result.projects.unclear == 0
    assert result.projects.newest == [
        Project("Nou", "POR", 7, "terminated", date(2021, 1, 1)),
        Project("Vechi", "POR", 1000, "finished", date(2017, 1, 1)),
        Project("Greșit", "POR", 1000, "finished", date(2205, 1, 1)),
        Project("Fără dată", "POR", None, "finished", None),
    ]
    assert SourceResult.model_validate_json(result.model_dump_json()) == result


async def test_a_company_without_projects(registered, portal):
    await run(registered, portal)

    result = await funds.fetch_projects(registered, OTHER, "ALTA COMPANIE SA")

    assert (result.status, result.partial) == ("not_found", False)
    assert (result.projects.total, result.projects.newest, result.projects.missing) == (0, [], [])
    assert result.projects.programmes == dict.fromkeys(funds.PROGRAMMES, CUT_OFF)


@pytest.mark.parametrize("written", [NAME, "EXEMPLU PROIECTE"])
async def test_a_name_that_several_companies_have_is_unclear_and_attributed_to_none(registered, portal, written):
    await register(registered, (OWN, NAME), (OTHER, "EXEMPLU PROIECTE S.R.L."))
    portal.only(row(written, code=1), row(written, code=2))
    await run(registered, portal)

    # The last one has the name by now, and the registry does not know that yet.
    for cui in (OWN, OTHER, 99):
        result = await funds.fetch_projects(registered, cui, NAME)
        assert (result.status, result.partial) == ("not_found", True)
        projects = result.projects
        assert (projects.total, projects.newest, projects.unclear, projects.unlisted) == (0, [], 2, False)


@pytest.mark.parametrize(
    ("written", "company", "own"),
    [
        ("EXEMPLU PROIECTE SRL", NAME, True),
        ("SC Exemplu Proiecte S.R.L.", NAME, True),
        ("EXEMPLU PROIECTE Societate cu răspundere limitată", NAME, True),
        ("EXEMPLU PROIECTE S.R.L.-D.", NAME, True),
        ("EXEMPLU PROIECTE SRL", "EXEMPLU PROIECTE SRL-D", True),
        ("EXEMPLU PROIECTE", NAME, True),
        ("EXEMPLU PROIECTE S.A.", "EXEMPLU PROIECTE SA", True),
        ("EXEMPLU PROIECTE societate pe acțiuni", "EXEMPLU PROIECTE SA", True),
        ("EXEMPLU PROIECTE S.C.S.", "EXEMPLU PROIECTE SCS", True),
        ("EXEMPLU PROIECTE SA", NAME, False),
        ("EXEMPLU PROIECTE S.A.", NAME, False),
        ("EXEMPLU PROIECTE SRL", "EXEMPLU PROIECTE SA", False),
        ("EXEMPLU PROIECTE SNC", "EXEMPLU PROIECTE SCS", False),
        # The form of the company is not known.
        ("EXEMPLU PROIECTE SRL", "EXEMPLU PROIECTE", False),
    ],
)
async def test_a_project_of_another_legal_form_is_unclear(registered, portal, written, company, own):
    await register(registered, (OWN, company))
    portal.only(row(written))
    await run(registered, portal)

    result = await funds.fetch_projects(registered, OWN, company)

    assert (result.status, result.partial) == (("ok", False) if own else ("not_found", True))
    assert (result.projects.total, len(result.projects.newest), result.projects.unclear) == (own, own, not own)


async def test_the_form_comes_from_the_registry_only_if_anaf_gives_none(registered, portal):
    portal.only(row())
    await run(registered, portal)

    for name, own in (("EXEMPLU PROIECTE", True), ("EXEMPLU PROIECTE SA", False)):
        projects = (await funds.fetch_projects(registered, OWN, name)).projects
        assert (projects.total, projects.unclear) == (own, not own)


async def test_the_form_tells_companies_with_one_name_apart(registered, portal):
    await register(registered, (OWN, NAME), (OTHER, "EXEMPLU PROIECTE SA"))
    portal.only(
        row(code=1, title="Al SRL"), row("EXEMPLU PROIECTE SA", code=2, title="Al SA"), row("EXEMPLU PROIECTE", code=3)
    )
    await run(registered, portal)

    for cui, name, title in ((OWN, NAME, "Al SRL"), (OTHER, "EXEMPLU PROIECTE SA", "Al SA")):
        result = await funds.fetch_projects(registered, cui, name)
        # Nobody can tell whose the one without a form is, and one of another form is always unclear.
        assert (result.status, result.partial, result.projects.unclear) == ("ok", True, 2)
        assert (result.projects.total, [project.title for project in result.projects.newest]) == (1, [title])


@pytest.mark.parametrize("others", [["SA", "SRL-D"], ["SA", ""]], ids=["the same form", "a form not known"])
async def test_the_form_tells_nothing_if_another_company_may_have_it(registered, portal, others):
    companies = [(OTHER + number, f"EXEMPLU PROIECTE {form}") for number, form in enumerate(others)]
    await register(registered, (OWN, NAME), *companies)
    portal.only(row())
    await run(registered, portal)

    projects = (await funds.fetch_projects(registered, OWN, NAME)).projects

    assert (projects.total, projects.unclear) == (0, 1)


async def test_beneficiaries_of_one_project_with_different_forms_are_two(registered, portal):
    portal.only(row(code=1), row("EXEMPLU PROIECTE SA", code=1), row(code=1))

    await run(registered, portal)

    assert sorted(await stored(registered, "form")) == [("SA",), ("SRL",)]


@pytest.mark.parametrize(
    ("written", "company"),
    [
        ("EXEMPLU PROIECTE SRL BUCURESTI", NAME),
        ("EXEMPLU PROIECTE SRL (LIDER)", NAME),
        ("SC Exemplu Proiecte S.R.L., comuna Exemplu, județul Cluj", NAME),
        ("EXEMPLU PROIECTE S.R.L.(fosta ALTCEVA SRL)", NAME),
        ("EXEMPLU PROIECTE S.R.L.-D. Cluj", NAME),
        ("Exemplu Proiecte srl Cluj", NAME),
        ("EXEMPLU PROIECTE Societate cu răspundere limitată Cluj", NAME),
        ("EXEMPLU PROIECTE S.A. Buzău", "EXEMPLU PROIECTE SA"),
        ("Exemplu Proiecte SA Buzău", "EXEMPLU PROIECTE SA"),
        ("EXEMPLU PROIECTE societate pe acțiuni Buzău", "EXEMPLU PROIECTE SA"),
        ("EXEMPLU PROIECTE SNC Buzău", "EXEMPLU PROIECTE SNC"),
        ("EXEMPLU PROIECTE RA/Serviciul X", "EXEMPLU PROIECTE RA"),
        ("CABINET EXEMPLU SRL CLUJ", "CABINET EXEMPLU SRL"),
        (f"L: EXEMPLU PROIECTE SRL Cluj CUI {OWN} ; PARTENERI:- 1-ALTA COMPANIE SA", NAME),
        # The hyphen is no part of a word here.
        ("EXEMPLU PROIECTE SRL-Cluj", NAME),
        ("EXEMPLU PROIECTE - SA Buzău", "EXEMPLU PROIECTE SA"),
        ("EXEMPLU PROIECTE SA - Buzău", "EXEMPLU PROIECTE SA"),
        # No name comes before the first form.
        ("SRL EXEMPLU SRL CLUJ", "SRL EXEMPLU SRL"),
    ],
)
async def test_words_after_the_legal_form_do_not_hide_the_company(registered, portal, caplog, written, company):
    caplog.set_level(logging.DEBUG)
    await register(registered, (OWN, company))
    portal.only(row(written))

    await run(registered, portal)

    result = await funds.fetch_projects(registered, OWN, company)
    assert (result.status, result.partial, result.projects.total, result.projects.unclear) == ("ok", False, 1, 0)
    assert "1 rows have it only without the words after the legal form" in caplog.text and "Cluj" not in caplog.text


@pytest.mark.parametrize(
    ("written", "company"),
    [
        ("EXEMPLU sa fie bine", "EXEMPLU SA"),
        ("EXEMPLU SĂ FIE BINE", "EXEMPLU SA"),
        ("Exemplu s.a. din Cluj", "EXEMPLU SA"),
        # Initials.
        ("C.A.S.A. EXEMPLU", "CA SA"),
        ("EXEMPLU S.A.R.L. PARIS", "EXEMPLU SA"),
        ("EXEMPLU S.C.A. POPAS CLUJ", "EXEMPLU SCA"),
        ("EXEMPLU II CLUJ", "EXEMPLU"),
        ("SC EXEMPLU PROIECTE CLUJ", "EXEMPLU PROIECTE SRL"),
        ("SRL EXEMPLU CLUJ", "EXEMPLU SRL"),
        ("SC SRL CLUJ", "CLUJ SRL"),
        # A part of a word with a hyphen.
        ("MA-RA EXEMPLU", "MA RA"),
        ("EXEMPLU-SA CONSTRUCT", "EXEMPLU SA"),
        ("EXEMPLU RA-DU CONSTRUCT", "EXEMPLU RA"),
        ("EXEMPLU SA\u2011RO CONSTRUCT", "EXEMPLU SA"),
    ],
)
async def test_words_that_only_look_like_a_legal_form_are_no_end_of_a_name(registered, portal, written, company):
    await register(registered, (OWN, company), (OTHER, NAME + " DOI"))
    portal.only(row(written), row(NAME + " DOI", code=2, title="Altul"))

    await run(registered, portal)

    assert await stored(registered, "title") == [("Altul",)]


async def test_a_name_with_a_form_in_the_middle_is_not_cut_if_a_company_has_it(registered, portal):
    whole = "EXEMPLU PROIECTE SRL CLUJ"
    await register(registered, (OWN, NAME), (OTHER, f"{whole} SA"))
    portal.only(row(whole, title="Al celeilalte"))

    await run(registered, portal)

    assert (await funds.fetch_projects(registered, OWN, NAME)).status == "not_found"
    projects = (await funds.fetch_projects(registered, OTHER, f"{whole} SA")).projects
    assert [project.title for project in projects.newest] == ["Al celeilalte"]


@pytest.mark.parametrize(
    "companies",
    [
        [(OWN, NAME), (OTHER, NAME)],
        [(OWN, "EXEMPLU PROIECTE SA")],
        [(OWN, NAME), (OTHER, "EXEMPLU PROIECTE")],
    ],
    ids=["two with the form", "another form", "a form not known"],
)
async def test_a_cut_name_that_is_not_certainly_the_companys_is_unclear(registered, portal, companies):
    await register(registered, *companies)
    portal.only(row("EXEMPLU PROIECTE SRL CLUJ"))
    await run(registered, portal)

    result = await funds.fetch_projects(registered, *companies[0])

    assert (result.partial, result.projects.total, result.projects.unclear) == (True, 0, 1)


async def test_a_project_listed_with_and_without_the_place_is_counted_once(registered, portal):
    portal.only(row(value=5), row("EXEMPLU PROIECTE SRL CLUJ", value=9, stage="Reziliat"))
    portal.files["POC.xlsx"] = workbook(row("EXEMPLU PROIECTE SRL CLUJ", title="Alt program"))

    await run(registered, portal)

    assert await stored(registered, "programme, value, stage") == [("POC", 1000, "finished"), ("POR", 9, "terminated")]


@pytest.mark.parametrize("start", ["", "L: "])
def test_a_beneficiary_that_is_far_too_long_is_unreadable_and_takes_no_time(caplog, start):
    caplog.set_level(logging.INFO)
    longest = f"{start}EXEMPLU LUNG SRL {'x ' * 1800}"
    endless = f"{start}{'SECRET SRL ' * 20_000}"
    rows = [row(code=code) for code in range(200)]
    content = workbook(*rows, row(longest, code=998), row(endless, code=999))

    began = monotonic()
    found = funds._read(content, "POR")

    assert monotonic() - began < 5
    assert len(found) == 201 and any(project.cut == (" EXEMPLU LUNG ", "SRL") for project in found)
    assert "1 unreadable rows" in caplog.text and "SECRET" not in caplog.text


SOLE_TRADERS = [
    "PERSOANA SECRETA PFA",
    "PERSOANA SECRETA P.F.A.",
    "P.F.A. PERSOANA SECRETA",
    "PERSOANA SECRETA P. F. A. (CLUJ)",
    "Persoana Secreta persoană fizică autorizată",
    "PERSOANA SECRETA II",
    "I.I. PERSOANA SECRETA",
    "PERSOANA SECRETA Întreprindere Individuală",
    "Întreprinderea individuală PERSOANA SECRETA",
    "PERSOANA SECRETA I.F.",
    "IF PERSOANA SECRETA",
    "PERSOANA SECRETA întreprindere familială",
    "PERSOANA SECRETA ASOCIAȚIE FAMILIALĂ",
    "PERSOANA SECRETA A.F.",
    "C.M.I. DR. PERSOANA SECRETA",
    "Cabinet medical individual PERSOANA SECRETA",
    "CABINET DE AVOCAT PERSOANA SECRETA",
    "PERSOANA SECRETA - Cabinet stomatologic",
    "BIROU INDIVIDUAL NOTARIAL PERSOANA SECRETA",
    "PERSOANA SECRETA PFA CLUJ",
    "PERSOANA SECRETA II, comuna Exemplu",
]


@pytest.mark.parametrize("written", SOLE_TRADERS)
async def test_a_sole_trader_is_not_stored_even_if_a_company_has_the_name(registered, portal, caplog, written):
    caplog.set_level(logging.DEBUG)
    # One whose name has the same words, and one that is called what the person is.
    await register(registered, (OWN, NAME), (OTHER, f"{written} SRL"), (99, "PERSOANA SECRETA SRL"))
    portal.only(row(code=1), row(written, code=2))

    await run(registered, portal)

    assert await stored(registered, "search") == [(" EXEMPLU PROIECTE ",)]
    assert "1 of sole traders" in caplog.text and "SECRET" not in caplog.text
    projects = (await funds.fetch_projects(registered, OTHER, f"{written} SRL")).projects
    assert (projects.total, projects.unclear) == (0, 0)


@pytest.mark.parametrize("name", ["CABINET EXEMPLU SRL", "EXEMPLU II SA", "PFA CONSULT S.R.L.", "EXEMPLU IFA"])
async def test_a_company_whose_name_has_such_words_is_stored(registered, portal, name):
    await register(registered, (OWN, name))
    portal.only(row(name))

    await run(registered, portal)

    assert (await funds.fetch_projects(registered, OWN, name)).projects.total == 1


@pytest.mark.parametrize(
    ("company", "name"),
    [
        (NAME, "EXEMPLU PROIECTE SRL - ÎN INSOLVENȚĂ"),
        (NAME, "EXEMPLU PROIECTE SRL ÎN LICHIDARE"),
        ("EXEMPLU PROIECTE SA", "EXEMPLU PROIECTE SA - societate în faliment"),
        (NAME, "EXEMPLU PROIECTE SRL - ÎN INSOLVENȚĂ, IN INSOLVENCY, EN PROCEDURE COLLECTIVE"),
        (NAME, "EXEMPLU PROIECTE S.R.L. ÎN PROCEDURA INSOLVENȚEI"),
        ("EXEMPLU PROIECTE SA", "EXEMPLU PROIECTE SA - RADIATĂ"),
    ],
)
async def test_the_state_that_anaf_gives_with_the_name_does_not_hide_the_projects(registered, portal, company, name):
    await register(registered, (OWN, company), (OTHER, "EXEMPLU PROIECTE SNC"))
    portal.only(row(company, code=1), row("EXEMPLU PROIECTE SNC", code=2))
    await run(registered, portal)

    result = await funds.fetch_projects(registered, OWN, name)

    # The form, which tells the two companies apart, is found too.
    assert (result.status, result.projects.total, result.projects.unclear) == ("ok", 1, 1)
    assert not result.projects.unlisted


@pytest.mark.parametrize("name", ["EXEMPLU PROIECTE SRL CLUJ", "EXEMPLU PROIECTE SRL MEDIA SA"])
async def test_what_follows_the_legal_form_is_left_out_only_if_the_registry_does_so(registered, portal, name):
    """Otherwise it may be part of the name, and the shorter one is another company's."""
    await register(registered, (OTHER, NAME))
    portal.only(row(NAME))
    await run(registered, portal)

    result = await funds.fetch_projects(registered, OWN, name)

    assert (result.status, result.partial) == ("not_found", True)
    assert (result.projects.total, result.projects.unclear, result.projects.unlisted) == (0, 0, True)


@pytest.mark.parametrize("name", ["CONSULTANȚĂ ÎN INSOLVENȚĂ", "CONSULTANȚĂ ÎN INSOLVENȚĂ SRL"])
async def test_words_such_as_a_state_that_are_part_of_a_name_are_not_left_out(registered, portal, name):
    """Without them the name is that of another company, whose projects must not be shown."""
    await register(registered, (OWN, name), (OTHER, "CONSULTANȚĂ SRL"))
    portal.only(row(name, code=1), row("CONSULTANȚĂ SRL", code=2), row("CONSULTANȚĂ SRL", code=3))
    await run(registered, portal)

    result = await funds.fetch_projects(registered, OWN, name)

    assert (result.status, result.partial, result.projects.total) == ("ok", False, 1)


async def test_a_shared_name_without_projects_has_none(registered, portal):
    await register(registered, (OWN, NAME), (OTHER, "FARA SRL"), (99, "FARA SA"))
    await run(registered, portal)

    result = await funds.fetch_projects(registered, OTHER, "FARA SRL")

    assert (result.status, result.partial, result.projects.unclear) == ("not_found", False, 0)


@pytest.mark.parametrize("name", ["COMUNA EXEMPLU", "SRL", ""])
async def test_a_name_that_the_registry_lacks_is_not_a_clean_result(registered, portal, name):
    """Its projects would not have been stored: a town hall, for example, has many."""
    await run(registered, portal)

    result = await funds.fetch_projects(registered, 4267117, name)

    assert (result.status, result.partial) == ("not_found", True)
    assert (result.projects.total, result.projects.unclear, result.projects.unlisted) == (0, 0, True)


async def test_at_most_ten_projects_are_listed_and_the_titles_are_cut(registered, portal):
    portal.only(*(row(code=n, title=f"{n} {'W' * 5000}") for n in range(30)))
    await run(registered, portal)

    projects = (await funds.fetch_projects(registered, OWN, NAME)).projects

    assert (projects.total, len(projects.newest)) == (30, 10)
    assert max(len(project.title) for project in projects.newest) == 300
