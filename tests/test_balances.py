"""The yearly files of balance sheets: which count, how their columns are read and when they are refused."""

import asyncio
import json
import logging
from datetime import UTC, date, datetime

import httpx
import pytest

from company_check import db
from company_check.details import FIGURES
from company_check.models import Fact, Industry, Measure, SourceResult
from company_check.sources import balances
from company_check.sources.common import ImportFailedError, ImportRunningError

PUBLISHER = "f62a6d6d-677e-4815-8b68-56ebc559d6fc"
ONRC = "16c83dbe-5a2b-466b-abda-7722354b665c"
CODES_TITLE = (
    "Nomenclatoare utilizate în decodificarea stării firmei, a obiectului de activitate și a versiunii CAEN"
    " - 03.12.2024"
)
CAEN_HEADER = "SECTIUNEA^SUBSECTIUNEA^DIVIZIUNEA^GRUPA^CLASA^DENUMIRE^VERSIUNE_CAEN"
# Where each key stands among the I columns, by the number of columns of the file.
NUMBERS = {
    23: (14, 15, 16, 19, 20, 1, 2, 3, 4, 5, 10, 7, 21),
    22: (13, 14, 15, 18, 19, 1, 2, 3, 4, 5, 10, 7, 20),
    21: (12, 13, 14, 17, 18, 1, 2, 3, 4, 5, 10, 7, 19),
}


def values(base: int) -> dict:
    return {key: base + position for position, key in enumerate(FIGURES)}


def table(*companies, width: int = 22) -> bytes:
    """A file of so many columns. A company is a CUI and the figure its keys count up from, or a dict of figures, and
    perhaps its CAEN code."""
    lines = [",".join(["CUI", "CAEN", *(f"I{number}" for number in range(1, width - 1))])]
    for cui, figures, *caen in companies:
        figures = values(figures) if isinstance(figures, int) else figures
        cells = ["999"] * (width - 2)
        for key, number in zip(FIGURES, NUMBERS[width], strict=True):
            cells[number - 1] = str(figures.get(key, ""))
        lines.append(",".join([str(cui), caen[0] if caen else "6201", *cells]))
    return "".join(f"{line}\r\n" for line in lines).encode()


async def in_pieces(content: bytes, size: int = 2**16):
    """As a download, which comes in parts."""
    for start in range(0, len(content), size):
        yield content[start : start + size]


TITLES = {2023: "situatii_financiare2023", 2024: "situatii_financiare_2024_actualizat", 2025: "sitfin2025_act2026"}


def activity_names(*rows: tuple[str, str, str]) -> bytes:
    """N_CAEN.CSV with a row for each code, name and edition, after one for a division."""
    lines = [CAEN_HEADER, "A^  ^01^   ^    ^Agricultură^2"]
    lines += [f"A^  ^{code[:2]}^{code[:3]}^{code}^{name}^{edition}" for code, name, edition in rows]
    return ("\ufeff" + "".join(f"{line}\r\n" for line in lines)).encode()


class Portal:
    """data.gov.ro with the datasets given to it."""

    def __init__(self) -> None:
        self.datasets: dict[str, list[dict]] = {}
        self.files: dict[str, bytes] = {}
        self.publisher = PUBLISHER
        self.downloaded: list[str] = []
        # The names of the activities, of the trade registry. None: its search finds nothing.
        self.names: bytes | None = activity_names(("6201", "Activități de test", "2"))

    def add(self, dataset: int, name: str, content: bytes, changed: str = "2024-01-01T00:00:00") -> str:
        file = f"{dataset}-{len(self.files)}.txt"
        self.files[file] = content
        title = TITLES.get(dataset, f"situatii_financiare_{dataset}")
        url = f"https://data.gov.ro/dataset/x/{file}"
        self.datasets.setdefault(title, []).append({"id": file, "name": name, "url": url, "created": changed})
        return file

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("package_search"):
            resources = [{"name": "N_CAEN.CSV", "url": "https://data.gov.ro/dataset/x/n_caen.csv"}]
            found = {"name": "coduri", "title": CODES_TITLE, "resources": resources, "organization": {"id": ONRC}}
            results = [] if self.names is None else [found]
            return httpx.Response(200, json={"result": {"results": results}})
        if request.url.path.endswith("n_caen.csv"):
            return httpx.Response(200, content=in_pieces(self.names))
        if request.url.path.endswith("package_show"):
            resources = self.datasets.get(request.url.params["id"])
            if resources is None:
                return httpx.Response(404)
            result = {"resources": resources, "organization": {"id": self.publisher}}
            return httpx.Response(200, json={"result": result})
        file = request.url.path.rpartition("/")[2]
        self.downloaded.append(file)
        content = self.files[file]
        return httpx.Response(200, content=in_pieces(content) if isinstance(content, bytes) else content)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))


@pytest.fixture(autouse=True)
def small_floor(monkeypatch):
    monkeypatch.setattr(balances, "MIN_COMPANIES", 1)


@pytest.fixture
def portal():
    return Portal()


async def run(pool, portal, **arguments) -> int:
    async with portal.client() as client:
        return await balances.import_latest(pool, client, **arguments)


async def stored(pool) -> dict[tuple[int, int], dict]:
    rows = await pool.fetch("SELECT * FROM balance_sheet")
    return {(row["cui"], row["year"]): {key: row[key] for key in FIGURES} for row in rows}


async def revenues(pool) -> dict[tuple[int, int], int]:
    return {company: figures["net_revenue"] for company, figures in (await stored(pool)).items()}


def test_the_keys_are_those_of_the_details():
    assert balances.KEYS == FIGURES


async def test_each_layout_gives_the_same_figures(pool, portal):
    portal.add(2011, "WEB_UU_2011.txt", table((11, 100), width=21))
    portal.add(2016, "WEB_UU_AN2016.txt", table((11, 100), width=22))
    portal.add(2008, "web_2008.txt", table((11, 100), width=23))

    assert await run(pool, portal) == 2016

    assert await stored(pool) == {(11, year): values(100) for year in (2008, 2011, 2016)}
    row = await pool.fetchrow("SELECT years, imported_at FROM balance_import")
    assert row["years"] == [2008, 2011, 2016] and row["imported_at"]


# The I column of each figure in the files of 23, 22 and 21 columns. Written out by name: the columns must not move
# if `details.FIGURES` is put in another order.
COLUMNS = {
    "net_revenue": (14, 13, 12),
    "total_income": (15, 14, 13),
    "total_expenses": (16, 15, 14),
    "net_profit": (19, 18, 17),
    "net_loss": (20, 19, 18),
    "fixed_assets": (1, 1, 1),
    "current_assets": (2, 2, 2),
    "inventories": (3, 3, 3),
    "receivables": (4, 4, 4),
    "cash": (5, 5, 5),
    "total_equity": (10, 10, 10),
    "total_debt": (7, 7, 7),
    "employees": (21, 20, 19),
}


@pytest.mark.parametrize(("position", "width"), list(enumerate((23, 22, 21))))
async def test_each_figure_is_read_from_its_own_column(pool, portal, position, width):
    header = ",".join(["CUI", "CAEN", *(f"I{number}" for number in range(1, width - 1))])
    # Each cell has the number of its column.
    row = ",".join(["11", "6201", *map(str, range(1, width - 1))])
    portal.add(2019, "WEB_UU_AN2019.txt", f"{header}\r\n{row}\r\n".encode())

    await run(pool, portal)

    assert (await stored(pool))[11, 2019] == {key: numbers[position] for key, numbers in COLUMNS.items()}


async def test_blank_and_zero_figures_are_null_and_negative_ones_are_kept(pool, portal):
    portal.add(2019, "WEB_UU_AN2019.txt", table((11, {"total_equity": -5, "cash": 0})))

    await run(pool, portal)

    assert (await stored(pool))[11, 2019] == dict.fromkeys(FIGURES) | {"total_equity": -5}


async def test_the_newest_edition_counts(pool, portal):
    portal.add(2019, "WEB_BL_BS_SL_AN2019.txt", table((11, 100)))
    portal.add(2019, "WEB_UU_AN2019.txt", table((12, 100)))
    portal.add(2021, "web_bl_bs_sl_an2019", table((11, 300)))

    assert await run(pool, portal) == 2019

    # The later dataset has no new edition of the small companies, so the first counts.
    assert await revenues(pool) == {(11, 2019): 300, (12, 2019): 100}
    assert len(portal.downloaded) == 2


@pytest.mark.parametrize("updated_first", [True, False])
async def test_an_updated_file_counts_before_the_first(pool, portal, updated_first):
    files = [("WEB_UU_AN2023.txt", 100), ("WEB_UU_AN2023 - actualizat", 300)]
    for name, base in reversed(files) if updated_first else files:
        portal.add(2023, name, table((11, base)))

    await run(pool, portal)

    assert await revenues(pool) == {(11, 2023): 300}


async def test_a_file_with_the_kind_in_its_name_counts_before_one_without(pool, portal):
    portal.add(2009, "web_BL_BS_SL_an2009.txt", table((11, 100), width=23))
    portal.add(2009, "web_2009.txt", table((11, 300), width=23), changed="2025-01-01T00:00:00")

    await run(pool, portal)

    assert await revenues(pool) == {(11, 2009): 100}


async def test_an_updated_file_counts_before_one_with_the_kind_in_its_name(pool, portal):
    portal.add(2009, "web_BL_BS_SL_an2009.txt", table((11, 100), width=23), changed="2025-01-01T00:00:00")
    portal.add(2009, "web_2009 - actualizat.txt", table((11, 300), width=23))

    await run(pool, portal)

    assert await revenues(pool) == {(11, 2009): 300}


async def test_files_of_other_forms_are_not_read(pool, portal):
    wanted = portal.add(2019, "WEB_BL_BS_SL_AN2019.txt", table((11, 100)))
    for name in (
        "WEB_ONG_AN2019.txt",
        "web_banci_2019.txt",
        "WEB_IFN_2019.txt",
        "WEBBROK2019.txt",
        "WEB_VM_2019.txt",
        "WEB_SIF_2019.txt",
        "WEB_PENSII_2019.txt",
        "WEBASIG2019.txt",
        "WEB_VS_2019.txt",
        "WEB_FOND_GARANTARE2019.txt",
        "WEB_Inst_de_credit_2019.txt",
        "WEB_BL_BS_SL_AN2019.csv",
        "Situatii financiare test",
    ):
        portal.add(2019, name, b"not read")

    await run(pool, portal)

    assert portal.downloaded == [wanted]


async def test_the_dataset_of_another_publisher_is_not_used(pool, portal):
    portal.add(2019, "WEB_UU_AN2019.txt", table((11, 100)))
    portal.publisher = "someone-else"

    with pytest.raises(ImportFailedError, match="no file"):
        await run(pool, portal)

    assert portal.downloaded == []


async def test_a_listed_company_comes_from_its_own_file(pool, portal):
    portal.add(2019, "WEB_BL_BS_SL_AN2019.txt", table((11, 100), (12, 100)))
    portal.add(2019, "WEB_UU_AN2019.txt", table((11, 200)))
    portal.add(2019, "WEB_IR_AN2019.txt", table((11, 300)))

    await run(pool, portal)

    assert await revenues(pool) == {(11, 2019): 300, (12, 2019): 100}


async def test_identical_repeats_count_once(pool, portal):
    portal.add(2018, "WEB_UU_AN2018.txt", table((11, 100), (11, 100), (11, 100)))

    await run(pool, portal)

    assert await revenues(pool) == {(11, 2018): 100}


async def test_different_repeats_are_dropped(pool, portal):
    portal.add(2018, "WEB_UU_AN2018.txt", table((11, 100), (12, 100), (11, 200), (11, 100)))

    await run(pool, portal)

    assert await revenues(pool) == {(12, 2018): 100}


async def imported(pool, portal, rows: int = 10) -> dict:
    """An import of two years with so many companies each, and what it stored."""
    portal.add(2018, "WEB_UU_AN2018.txt", table(*((cui, 100) for cui in range(11, 11 + rows))))
    portal.add(2019, "WEB_UU_AN2019.txt", table(*((cui, 100) for cui in range(11, 11 + rows))))
    await run(pool, portal)
    return await stored(pool)


def change(portal, year: int, content: bytes, title: str | None = None) -> None:
    title = title or f"situatii_financiare_{year}"
    (resource,) = portal.datasets[title]
    resource["last_modified"] = "2025-06-01T00:00:00"
    portal.files[resource["id"]] = content


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (table((11, 100), (12, 100))[:-2], "cut off"),
        (b"", "cut off"),
        (table((11, 100)) + b"12,6201,1,2\r\n", "another number of columns"),
        (table((11, 100), width=23).replace(b",I21", b""), "another number of columns"),
        (b"CUI,CAEN,I1\r\n11,6201,1\r\n", "another number of columns"),
        (table((11, {"cash": "1.5"})), "not a whole number"),
        (table((11, {"cash": "SECRET"})), "not a whole number"),
        (table(("SECRET", 100)), "not a whole number"),
        (table((11, {"cash": "9" * 30})), "not a whole number"),
        (table((3_000_000_000, 100)), "not a whole number"),
    ],
)
async def test_a_file_that_cannot_be_read_is_refused_and_the_old_data_stays(pool, portal, content, reason, force):
    before = await imported(pool, portal)
    change(portal, 2019, content)

    with pytest.raises(ImportFailedError, match=reason) as error:
        await run(pool, portal, force=force)

    assert await stored(pool) == before
    assert "SECRET" not in str(error.value)


async def test_a_much_smaller_year_is_refused_unless_forced(pool, portal):
    before = await imported(pool, portal)
    change(portal, 2019, table(*((cui, 100) for cui in range(11, 18))))

    with pytest.raises(ImportFailedError, match="2019 is too small: 7 companies, previously 10"):
        await run(pool, portal)
    assert await stored(pool) == before

    await run(pool, portal, force=True)
    assert len(await stored(pool)) == 17


async def test_a_lost_year_is_refused_unless_forced(pool, portal):
    before = await imported(pool, portal)
    del portal.datasets["situatii_financiare_2018"]

    with pytest.raises(ImportFailedError, match="2018"):
        await run(pool, portal)
    assert await stored(pool) == before

    assert await run(pool, portal, force=True) == 2019
    assert {year for _, year in await stored(pool)} == {2019}
    assert await pool.fetchval("SELECT years FROM balance_import") == [2019]


@pytest.mark.parametrize("kind", ["BL_BS_SL", "UU", "IR"])
async def test_a_lost_kind_of_file_is_refused_unless_forced(pool, portal, kind):
    files = {
        name: portal.add(2019, f"WEB_{name}_AN2019.txt", table((cui, 100)))
        for cui, name in enumerate(("BL_BS_SL", "UU", "IR"), start=11)
    }
    await run(pool, portal)
    before = await stored(pool)
    resources = portal.datasets["situatii_financiare_2019"]
    resources[:] = [resource for resource in resources if resource["id"] != files[kind]]

    with pytest.raises(ImportFailedError, match=f"2019 {kind}"):
        await run(pool, portal)
    assert await stored(pool) == before

    await run(pool, portal, force=True)
    assert len(await stored(pool)) == 2


@pytest.mark.parametrize("force", [False, True])
async def test_a_year_with_too_few_companies_is_always_refused(pool, portal, monkeypatch, force):
    monkeypatch.setattr(balances, "MIN_COMPANIES", 3)
    portal.add(2019, "WEB_UU_AN2019.txt", table((11, 100), (12, 100)))

    with pytest.raises(ImportFailedError, match="too small"):
        await run(pool, portal, force=force)

    assert await stored(pool) == {}
    assert await pool.fetchval("SELECT count(*) FROM balance_import") == 0


def test_the_floor_for_a_year(monkeypatch):
    monkeypatch.undo()
    assert balances.MIN_COMPANIES == 400_000


async def test_unchanged_files_are_not_downloaded_again(pool, portal):
    await imported(pool, portal)
    portal.downloaded.clear()

    assert await run(pool, portal) == 2019
    assert portal.downloaded == []

    change(portal, 2019, table(*((cui, 500) for cui in range(11, 21))))
    await run(pool, portal)
    assert (await revenues(pool))[11, 2019] == 500

    portal.downloaded.clear()
    await run(pool, portal, force=True)
    assert len(portal.downloaded) == 2


async def test_a_file_is_read_as_it_downloads(pool, portal):
    content = table(*((cui, 100) for cui in range(11, 111)))
    portal.add(2019, "WEB_UU_AN2019.txt", b"")

    portal.files["2019-0.txt"] = in_pieces(content, 7)

    await run(pool, portal)

    assert await stored(pool) == {(cui, 2019): values(100) for cui in range(11, 111)}


async def test_two_imports_are_kept_apart(pool, portal):
    portal.add(2019, "WEB_UU_AN2019.txt", table((11, 100)))
    async with pool.acquire() as other, other.transaction():
        await other.execute("SELECT pg_advisory_xact_lock($1)", db.BALANCES_LOCK)

        with pytest.raises(ImportRunningError):
            await asyncio.wait_for(run(pool, portal), 5)

    assert portal.downloaded == []


async def test_a_year_without_a_file_is_logged(pool, portal, caplog):
    caplog.set_level(logging.INFO)
    portal.add(2019, "WEB_UU_AN2019.txt", table((11, 100)))

    await run(pool, portal)

    (warning,) = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert "2008" in warning.getMessage() and "2025" in warning.getMessage()


# --- The industry of a company ---


async def codes(pool) -> dict[int, int | None]:
    return {row["cui"]: row["caen"] for row in await pool.fetch("SELECT cui, caen FROM balance_sheet")}


async def industries(pool) -> dict[tuple[int, str, str], tuple]:
    rows = await pool.fetch("SELECT * FROM industry")
    return {
        (row["year"], row["caen"], row["measure"]): (row["companies"], row["low"], row["middle"], row["high"])
        for row in rows
    }


async def names(pool) -> dict[int, str]:
    return {row["caen"]: row["name"] for row in await pool.fetch("SELECT * FROM caen_name")}


async def test_the_files_of_2024_and_2025_are_read(pool, portal):
    first = portal.add(2024, "WEB_UU_AN2024.txt", table((11, 100)))
    second = portal.add(2025, "WEB_IR_AN2025.txt", table((11, 200)))
    # Not wanted: the earlier edition of 2024, and what else the datasets hold.
    portal.datasets["situatii_financiare_2024"] = [
        {"id": "old", "name": "WEB_UU_AN2024.txt", "url": "https://data.gov.ro/x/old", "created": "2025-01-01"}
    ]
    for name in ("", "WEB_ONG_AN2024.txt", "WEB_UU_AN2024.csv"):
        portal.add(2024, name, b"not read")

    assert await run(pool, portal) == 2025

    assert portal.downloaded == [first, second]
    assert await revenues(pool) == {(11, 2024): 100, (11, 2025): 200}


async def test_the_caen_code_is_stored_and_an_odd_one_is_null(pool, portal):
    written = ["6201", "111", "0111", "", "62", "62011", "abcd", "-111", " 6201"]
    portal.add(2019, "WEB_UU_AN2019.txt", table(*((cui, 100, code) for cui, code in enumerate(written, start=11))))

    await run(pool, portal)

    assert await codes(pool) == {11: 6201, 12: 111, 13: 111} | dict.fromkeys(range(14, 20))


async def test_copies_that_differ_only_in_the_code_keep_the_figures(pool, portal):
    portal.add(2019, "WEB_UU_AN2019.txt", table((11, 100, "6201"), (11, 100, "6202"), (12, 100, ""), (12, 100, "6201")))

    await run(pool, portal)

    assert await revenues(pool) == {(11, 2019): 100, (12, 2019): 100}
    assert await codes(pool) == {11: None, 12: 6201}


def sheet(profit=0, loss=0, debt="", fixed="", current="", employees="", revenue=1000) -> dict:
    return {
        "net_revenue": revenue,
        "net_profit": profit,
        "net_loss": loss,
        "total_debt": debt,
        "fixed_assets": fixed,
        "current_assets": current,
        "employees": employees,
    }


async def five_companies(pool, portal) -> None:
    """Five with revenue and one without it in the code 0111, and their revenue of the year before."""
    before = {11: 800, 12: 500, 13: 2000, 15: 3000, 16: 1000}
    portal.add(2024, "WEB_UU_AN2024.txt", table(*((cui, {"net_revenue": value}, "") for cui, value in before.items())))
    now = {
        11: sheet(profit=100, debt=100, fixed=300, current=100, employees=3),
        12: sheet(profit=200, current=100, employees=1),
        13: sheet(loss=50, debt=2000, fixed=1000, employees=2),
        14: sheet(profit=300, debt=1, current=3, employees=7),
        15: sheet(profit=400, debt=500),
        16: sheet(revenue="", debt=1, current=1, employees=1),
    }
    portal.add(2025, "WEB_UU_AN2025.txt", table(*((cui, figures, "111") for cui, figures in now.items())))
    portal.names = activity_names(("0111", "Cultivarea cerealelor", "2"))
    await run(pool, portal)


async def test_the_quartiles_and_the_values_of_a_company(pool, portal, monkeypatch):
    monkeypatch.setattr(balances, "MIN_PEERS", 4)
    await five_companies(pool, portal)

    assert await balances.fetch_industry(pool, 11) == Industry(
        year=2025,
        caen="0111",
        name="Cultivarea cerealelor",
        margin=Measure(100, 100, 200, 300, level=4, companies=5),
        growth=Measure(250, -667, -500, 250, level=4, companies=4),
        debt_ratio=Measure(250, 0, 250, 333, level=4, companies=4),
        revenue_per_employee=Measure(333, 143, 333, 500, level=4, companies=4),
    )
    assert (await industries(pool))[2025, "0111", "margin"] == (5, 100, 200, 300)
    # A loss, and no year before for the next one.
    assert (await balances.fetch_industry(pool, 13)).margin.value == -50
    assert (await balances.fetch_industry(pool, 14)).growth is None
    assert (await balances.fetch_industry(pool, 15)).debt_ratio is None
    assert (await balances.fetch_industry(pool, 15)).revenue_per_employee is None


async def test_a_company_without_revenue_has_no_values(pool, portal, monkeypatch):
    monkeypatch.setattr(balances, "MIN_PEERS", 4)
    await five_companies(pool, portal)

    industry = await balances.fetch_industry(pool, 16)

    assert industry == Industry(year=2025, caen="0111", name="Cultivarea cerealelor")


async def test_ratios_are_rounded_and_cannot_fail_the_import(pool, portal, monkeypatch):
    monkeypatch.setattr(balances, "MIN_PEERS", 1)
    huge = 10**18 - 1
    portal.add(
        2025,
        "WEB_UU_AN2025.txt",
        table(
            (11, sheet(profit=1, revenue=2000), "1011"),
            (12, sheet(loss=1, revenue=2000), "2022"),
            (13, sheet(loss=huge, revenue=1, debt=huge, current=1), "3033"),
        ),
    )

    await run(pool, portal)

    assert (await balances.fetch_industry(pool, 11)).margin.value == 1
    assert (await balances.fetch_industry(pool, 12)).margin.value == -1
    worst = await balances.fetch_industry(pool, 13)
    assert (worst.margin.value, worst.debt_ratio.value) == (-(2**63 - 1), 2**63 - 1)


async def test_a_small_code_is_compared_with_its_first_digits(pool, portal, monkeypatch):
    monkeypatch.setattr(balances, "MIN_PEERS", 3)
    written = {11: "6201", 12: "6202", 13: "6202", 14: "6311", 15: "6399", 16: "6399", 17: "7010", 18: "7010"}
    portal.add(2025, "WEB_UU_AN2025.txt", table(*((cui, sheet(profit=cui), code) for cui, code in written.items())))

    await run(pool, portal)

    found = {cui: await balances.fetch_industry(pool, cui) for cui in (11, 14, 17)}
    assert {cui: (i.caen, i.margin) for cui, i in found.items()} == {
        11: ("6201", Measure(11, 11, 12, 13, level=3, companies=3)),
        14: ("6311", Measure(14, 14, 15, 16, level=2, companies=3)),
        # Too few even with two digits: the company's value without a comparison.
        17: ("7010", Measure(17)),
    }
    assert (found[17].margin.low, found[17].margin.level, found[17].margin.companies) == (None, None, 0)
    # No year before and no employees: no value.
    assert (found[17].growth, found[17].revenue_per_employee) == (None, None)
    stored_codes = {code for _, code, _ in await industries(pool)}
    assert stored_codes == {"620", "62", "63"}


async def test_each_measure_falls_back_by_itself(pool, portal, monkeypatch):
    monkeypatch.setattr(balances, "MIN_PEERS", 3)
    # All have a margin, but only two of the code 6201 have employees.
    companies = [(cui, sheet(employees=1), "6201") for cui in (11, 12)] + [(13, sheet(), "6201")]
    companies.append((14, sheet(employees=2), "6209"))
    portal.add(2025, "WEB_UU_AN2025.txt", table(*companies))

    await run(pool, portal)

    industry = await balances.fetch_industry(pool, 11)
    assert (industry.margin.level, industry.margin.companies) == (4, 3)
    assert industry.revenue_per_employee == Measure(1000, 500, 1000, 1000, level=3, companies=3)


@pytest.mark.parametrize(("own", "level"), [(30, 4), (29, 3)])
async def test_thirty_companies_are_enough(pool, portal, own, level):
    companies = [(cui, 100, "6201" if cui < 100 + own else "6202") for cui in range(100, 130)]
    portal.add(2025, "WEB_UU_AN2025.txt", table(*companies))

    await run(pool, portal)

    industry = await balances.fetch_industry(pool, 100)
    assert (industry.margin.level, industry.margin.companies) == (level, 30)


async def test_a_code_with_a_leading_zero_is_not_that_of_three_digits(pool, portal, monkeypatch):
    monkeypatch.setattr(balances, "MIN_PEERS", 2)
    companies = [(11, sheet(profit=1), "111"), (12, sheet(profit=2), "1110"), (13, sheet(profit=3), "1112")]
    portal.add(2025, "WEB_UU_AN2025.txt", table(*companies))

    await run(pool, portal)

    assert (await balances.fetch_industry(pool, 11)).margin == Measure(1)
    assert (await balances.fetch_industry(pool, 12)).margin.level == 3


async def test_only_the_three_newest_years_are_compared(pool, portal, monkeypatch):
    monkeypatch.setattr(balances, "MIN_PEERS", 1)
    for year, cui in ((2021, 12), (2022, 13), (2023, 14), (2025, 15)):
        portal.add(year, f"WEB_UU_AN{year}.txt", table((cui, 100), (11, 100) if year < 2025 else (16, 100)))

    await run(pool, portal)

    # 2023 is the third newest imported year, and 2025 - 2: no file of 2024 here.
    assert {year for year, _, _ in await industries(pool)} == {2023, 2025}
    # The company's newest year among them, and growth over the year before it.
    industry = await balances.fetch_industry(pool, 11)
    assert (industry.year, industry.growth.value) == (2023, 0)
    assert await balances.fetch_industry(pool, 13) is None
    assert await balances.fetch_industry(pool, 999) is None


async def test_without_an_import_or_a_code_there_is_no_industry(pool, portal):
    assert await balances.fetch_industry(pool, 11) is None

    portal.add(2025, "WEB_UU_AN2025.txt", table((11, 100, "")))
    await run(pool, portal)

    assert await balances.fetch_industry(pool, 11) is None


async def test_the_names_of_the_two_editions(pool, portal):
    portal.add(2025, "WEB_UU_AN2025.txt", table((11, 100)))
    portal.names = activity_names(
        ("0111", "Cereale", "2"),
        ("0111", "Cereale", "3"),
        ("4120", "Construcții", "2"),
        ("6201", "Programare", "2"),
        ("6201", "Altceva", "3"),
        ("6210", "Software", "3"),
        ("9999", "Veche", "1"),
    )

    await run(pool, portal)

    assert await names(pool) == {111: "Cereale", 4120: "Construcții", 6210: "Software"}
    assert (await balances.fetch_industry(pool, 11)).name is None


@pytest.mark.parametrize("content", [None, b"COD^NUME\r\n", activity_names()])
async def test_without_the_list_of_names_the_old_ones_stay(pool, portal, caplog, content):
    portal.add(2025, "WEB_UU_AN2025.txt", table((11, 100)))
    await run(pool, portal)
    portal.names = content

    await run(pool, portal, force=True)

    assert await names(pool) == {6201: "Activități de test"}
    assert "ImportFailedError" in caplog.text


async def test_a_slow_list_of_names_does_not_hold_the_import(pool, portal, monkeypatch, caplog):
    monkeypatch.setattr(balances, "NAMES_TIMEOUT_SECONDS", 0.2)

    async def never(client):
        await asyncio.Event().wait()

    monkeypatch.setattr(balances, "fetch_activity_names", never)
    portal.add(2025, "WEB_UU_AN2025.txt", table((11, 100)))

    await asyncio.wait_for(run(pool, portal), 5)

    assert await revenues(pool) == {(11, 2025): 100}
    assert "TimeoutError" in caplog.text


def test_the_time_limit_of_the_names():
    assert balances.NAMES_TIMEOUT_SECONDS == 60


@pytest.mark.parametrize(("offered", "kept", "force"), [(7, 10, False), (8, 8, False), (7, 7, True)])
async def test_a_much_shorter_list_of_names_is_refused_unless_forced(pool, portal, caplog, offered, kept, force):
    rows = [(f"{code}", "Nume", "2") for code in range(1000, 1010)]
    portal.names = activity_names(*rows)
    portal.add(2025, "WEB_UU_AN2025.txt", table((11, 100)))
    await run(pool, portal)
    portal.names = activity_names(*rows[:offered])
    change(portal, 2025, table((11, 200)), title=TITLES[2025])

    await run(pool, portal, force=force)

    assert len(await names(pool)) == kept
    assert await revenues(pool) == {(11, 2025): 200}
    assert ("names of the activities is too small" in caplog.text) == (kept == 10)


@pytest.mark.parametrize("year", [2023, 2024, 2025])
async def test_a_newest_year_without_a_kind_of_file_is_logged(pool, portal, caplog, year):
    for of_year in range(2022, 2026):
        portal.add(of_year, f"WEB_UU_AN{of_year}.txt", table((11, 100)))
        if of_year < year:
            portal.add(of_year, f"WEB_IR_AN{of_year}.txt", table((12, 100)))

    await run(pool, portal)

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    (warning,) = [message for message in warnings if "IR" in message]
    assert str(year) in warning and str(year - 1) in warning


async def test_an_older_year_without_a_kind_of_file_is_not_logged(pool, portal, caplog):
    portal.add(2021, "WEB_IR_AN2021.txt", table((12, 100)))
    for year in range(2021, 2026):
        portal.add(year, f"WEB_UU_AN{year}.txt", table((11, 100)))

    await run(pool, portal)

    assert not [record for record in caplog.records if "IR" in record.getMessage() and record.levelno >= 30]


async def test_an_import_from_before_the_industries_is_made_again(pool, portal):
    await imported(pool, portal)
    # As an earlier version of the code left it.
    await pool.execute(
        "UPDATE balance_import SET resources = ARRAY(SELECT regexp_replace(r, ' caen$', '') FROM unnest(resources) r)"
    )
    await pool.execute("UPDATE balance_sheet SET caen = NULL; DELETE FROM industry")
    portal.downloaded.clear()

    await run(pool, portal)

    assert len(portal.downloaded) == 2
    assert set((await codes(pool)).values()) == {6201}
    portal.downloaded.clear()
    await run(pool, portal)
    assert portal.downloaded == []


async def test_a_failed_import_keeps_the_industries(pool, portal, monkeypatch):
    monkeypatch.setattr(balances, "MIN_PEERS", 1)
    await imported(pool, portal)
    before = await industries(pool)
    change(portal, 2019, table((11, 100))[:-2])

    with pytest.raises(ImportFailedError, match="cut off"):
        await run(pool, portal)

    assert before and await industries(pool) == before
    assert await names(pool) == {6201: "Activități de test"}


# --- The older years of a report ---


class Anaf:
    """Answers each year as `answers` says: with a balance sheet, or "failed", "partial", "none" or "hang": never."""

    def __init__(self, monkeypatch) -> None:
        self.answers: dict[int, str] = {}
        self.asked: list[list[int]] = []
        # Set once a request hangs.
        self.hanging = asyncio.Event()
        monkeypatch.setattr(balances.anaf, "fetch_financials", self.fetch_financials)

    async def fetch_financials(self, client, cui, years):
        self.asked.append(years)
        (year,) = years
        answer = self.answers.get(year, "ok")
        if answer == "hang":
            self.hanging.set()
            await asyncio.Event().wait()
        facts = [] if answer in ("failed", "none") else [anaf_fact(year)]
        status = {"failed": "failed", "none": "not_found"}.get(answer, "ok")
        return SourceResult(source="anaf_financials", status=status, facts=facts, partial=answer == "partial")


def anaf_fact(year: int) -> Fact:
    return Fact(
        id=f"anaf_financials.net_revenue.{year}",
        key="net_revenue",
        value=year,
        source="anaf_financials",
        source_url="https://source.example/page",
        retrieved_at="2026-12-23T10:00:00Z",
        as_of=date(year, 12, 31),
    )


@pytest.fixture
def anaf(monkeypatch):
    return Anaf(monkeypatch)


def revenue_years(older) -> list[int]:
    return [int(fact.id.rpartition(".")[2]) for fact in older.facts if fact.key == "net_revenue"]


async def test_imported_years_come_from_the_table(pool, portal, anaf):
    portal.add(2015, "WEB_UU_AN2015.txt", table((11, {"net_revenue": 500, "total_equity": -5}), (12, 100)))
    portal.add(2023, "WEB_UU_AN2023.txt", table((11, 900)))
    await run(pool, portal)
    imported_at = await pool.fetchval("SELECT imported_at FROM balance_import")

    older = await balances.fetch_older(pool, None, 11, 2023)

    # 2023 is not before 2023.
    from_files = [fact for fact in older.facts if fact.source_url.startswith("https://data.gov.ro/")]
    assert {fact.as_of.year for fact in from_files} == {2015}
    facts = {fact.id: fact for fact in older.facts}
    assert {f"anaf_financials.{key}.2015" for key in FIGURES} <= facts.keys()
    revenue = facts["anaf_financials.net_revenue.2015"]
    assert (revenue.key, revenue.value, revenue.source) == ("net_revenue", 500, "anaf_financials")
    assert revenue.source_url == "https://data.gov.ro/dataset/situatii_financiare_2015"
    assert (revenue.as_of, revenue.retrieved_at) == (date(2015, 12, 31), imported_at)
    assert facts["anaf_financials.total_equity.2015"].value == -5
    # Blank in the file, which ANAF writes as zero.
    assert facts["anaf_financials.cash.2015"].value == 0
    assert older.since == 2008
    assert older.missing == [year for year in range(2008, 2019) if year != 2015]
    assert anaf.asked == [[2019], [2020], [2021], [2022]]


async def test_an_imported_year_without_the_company_is_not_missing(pool, portal, anaf):
    portal.add(2015, "WEB_UU_AN2015.txt", table((12, 100)))
    await run(pool, portal)

    older = await balances.fetch_older(pool, None, 11, 2016)

    assert older.facts == []
    assert 2015 not in older.missing


async def test_an_imported_recent_year_is_not_asked_from_anaf(pool, portal, anaf):
    portal.add(2023, "WEB_UU_AN2023.txt", table((11, 900)))
    await run(pool, portal)

    older = await balances.fetch_older(pool, None, 11, 2024)

    assert anaf.asked == [[2019], [2020], [2021], [2022]]
    facts = {fact.id: fact for fact in older.facts}
    assert facts["anaf_financials.net_revenue.2023"].source_url == (
        "https://data.gov.ro/dataset/situatii_financiare2023"
    )


async def test_a_recent_year_that_is_not_imported_is_asked_from_anaf(pool, anaf):
    anaf.answers = {2020: "failed", 2021: "partial", 2022: "none"}

    older = await balances.fetch_older(pool, None, 11, 2024)

    assert anaf.asked == [[2019], [2020], [2021], [2022], [2023]]
    assert revenue_years(older) == [2019, 2023]
    assert older.missing == [*range(2008, 2019), 2020, 2021]


async def test_without_an_import_the_years_before_2019_are_missing(pool, anaf):
    older = await balances.fetch_older(pool, None, 11, 2023)

    assert (older.since, older.missing) == (2008, list(range(2008, 2019)))
    assert revenue_years(older) == [2019, 2020, 2021, 2022]


async def test_a_database_error_does_not_fail_the_check(pool, anaf, caplog):
    await pool.execute("DROP TABLE balance_sheet")

    older = await balances.fetch_older(pool, None, 11, 2023)

    assert older.missing == list(range(2008, 2019))
    assert revenue_years(older) == [2019, 2020, 2021, 2022]
    assert "UndefinedTableError" in caplog.text


async def test_an_unexpected_error_of_anaf_leaves_the_year_missing(pool, monkeypatch):
    async def fail(client, cui, years):
        raise KeyError("SECRET")

    monkeypatch.setattr(balances.anaf, "fetch_financials", fail)

    older = await balances.fetch_older(pool, None, 11, 2021)

    assert older.missing == list(range(2008, 2021))


async def test_anaf_is_asked_for_older_years_only_after_the_newer_ones(pool, anaf):
    newer = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(balances.fetch_older(pool, None, 11, 2021, after=newer))
    await asyncio.sleep(0.2)
    assert anaf.asked == []

    newer.set_result(None)
    await asyncio.wait_for(task, 5)

    assert anaf.asked == [[2019], [2020]]


async def test_older_years_not_answered_in_time_are_missing(pool, anaf, monkeypatch, caplog):
    monkeypatch.setattr(balances, "LIVE_TIMEOUT_SECONDS", 0.2)
    anaf.answers = {2020: "hang"}

    older = await asyncio.wait_for(balances.fetch_older(pool, None, 11, 2023), 5)

    assert revenue_years(older) == [2019]
    assert older.missing == [*range(2008, 2019), 2020, 2021, 2022]
    # One limit for all of them, so no more are asked after it.
    assert anaf.asked == [[2019], [2020]]
    assert "TimeoutError" in caplog.text


async def test_the_time_limit_starts_after_the_newer_years(pool, anaf, monkeypatch):
    monkeypatch.setattr(balances, "LIVE_TIMEOUT_SECONDS", 0.2)

    older = await balances.fetch_older(pool, None, 11, 2021, after=asyncio.sleep(0.4))

    assert revenue_years(older) == [2019, 2020]


async def test_a_cancelled_check_stops_asking_for_older_years(pool, anaf):
    anaf.answers = {2019: "hang"}
    task = asyncio.create_task(balances.fetch_older(pool, None, 11, 2021))
    await asyncio.wait_for(anaf.hanging.wait(), 5)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert anaf.asked == [[2019]]


async def imported_without_the_company(pool, portal) -> None:
    """2018, 2022 and 2023 are imported, and only 2023 has a row for the company 11."""
    portal.add(2018, "WEB_UU_AN2018.txt", table((12, 100)))
    portal.add(2022, "WEB_UU_AN2022.txt", table((12, 100)))
    portal.add(2023, "WEB_UU_AN2023.txt", table((11, 900)))
    await run(pool, portal)


async def test_a_recent_year_without_a_row_is_asked_from_anaf(pool, portal, anaf):
    await imported_without_the_company(pool, portal)

    older = await balances.fetch_older(pool, None, 11, 2024)

    # In order, together with the years that are not imported. Not 2018, which is before those of ANAF, nor 2023.
    assert anaf.asked == [[2019], [2020], [2021], [2022]]
    assert revenue_years(older) == [2019, 2020, 2021, 2022, 2023]
    (found,) = [fact for fact in older.facts if fact.id == "anaf_financials.net_revenue.2022"]
    assert found.source_url == "https://source.example/page"
    assert older.missing == list(range(2008, 2018))


async def test_a_recent_year_that_anaf_does_not_have_either_is_not_missing(pool, portal, anaf):
    await imported_without_the_company(pool, portal)
    anaf.answers = {2022: "none"}

    older = await balances.fetch_older(pool, None, 11, 2024)

    assert revenue_years(older) == [2019, 2020, 2021, 2023]
    assert older.missing == list(range(2008, 2018))


@pytest.mark.parametrize("answer", ["failed", "partial", "hang"])
async def test_a_recent_year_without_a_row_is_missing_if_anaf_does_not_answer(pool, portal, anaf, monkeypatch, answer):
    monkeypatch.setattr(balances, "LIVE_TIMEOUT_SECONDS", 0.2)
    await imported_without_the_company(pool, portal)
    anaf.answers = {2022: answer}

    older = await asyncio.wait_for(balances.fetch_older(pool, None, 11, 2024), 5)

    assert revenue_years(older) == [2019, 2020, 2021, 2023]
    assert older.missing == [*range(2008, 2018), 2022]


async def test_anaf_is_not_asked_when_the_imported_years_have_rows(pool, portal, anaf):
    for year in (2019, 2020):
        portal.add(year, f"WEB_UU_AN{year}.txt", table((11, 100)))
    await run(pool, portal)
    # Nor is it waited for: there is nothing to ask.
    never = asyncio.get_running_loop().create_future()

    older = await asyncio.wait_for(balances.fetch_older(pool, None, 11, 2021, after=never), 5)

    assert anaf.asked == []
    assert revenue_years(older) == [2019, 2020]


@pytest.mark.parametrize("answer", ["failed", "partial"])
async def test_without_any_figures_an_imported_year_proves_nothing(pool, portal, anaf, answer):
    # As of a bank: the files have only the standard form, and ANAF's answers cannot be read.
    for year in (*range(2008, 2019), 2023):
        portal.add(year, f"WEB_UU_AN{year}.txt", table((12, 100)))
    await run(pool, portal)
    anaf.answers = dict.fromkeys(range(2019, 2023), "none") | {2021: answer}

    older = await balances.fetch_older(pool, None, 11, 2023)

    assert older.facts == []
    assert older.missing == [*range(2008, 2019), 2021]


async def test_imported_years_are_checked_when_anaf_has_none_for_all_the_others(pool, portal, anaf):
    for year in (*range(2008, 2019), 2023):
        portal.add(year, f"WEB_UU_AN{year}.txt", table((12, 100)))
    await run(pool, portal)
    anaf.answers = dict.fromkeys(range(2019, 2023), "none")

    older = await balances.fetch_older(pool, None, 11, 2023)

    assert (older.facts, older.missing) == ([], [])


async def saved(pool, cui: int, status: str | None) -> None:
    comparison = status and {"status": status}
    report = json.dumps({"comparison": comparison, "results": []})
    await db.save_report(pool, cui, "en", report, datetime(2026, 12, 1, tzinfo=UTC))


async def kept(pool) -> list[int]:
    return [row["cui"] for row in await pool.fetch("SELECT cui FROM report_cache ORDER BY cui")]


async def test_an_import_forgets_the_reports_that_found_nothing_imported(pool, portal):
    for cui, status in enumerate(("not_imported", "ok", "not_listed", "failed", None), 11):
        await saved(pool, cui, status)
    baseline = json.dumps({"comparison": {"status": "not_imported"}})
    await db.save_watch(pool, 1, 11, "en", baseline, datetime(2026, 12, 1, tzinfo=UTC))
    portal.add(2025, "WEB_UU_AN2025.txt", table((11, 100)))

    await run(pool, portal)

    assert await kept(pool) == [12, 13, 14, 15]
    assert await pool.fetchval("SELECT count(*) FROM watch") == 1


async def test_a_failed_import_forgets_no_report(pool, portal):
    await saved(pool, 11, "not_imported")
    portal.add(2025, "WEB_UU_AN2025.txt", b"")

    with pytest.raises(ImportFailedError):
        await run(pool, portal)

    assert await kept(pool) == [11]


@pytest.mark.parametrize("listed", [True, False])
async def test_missing_names_are_fetched_without_loading_the_balance_sheets_again(pool, portal, listed):
    portal.names = None
    portal.add(2025, "WEB_UU_AN2025.txt", table((11, 100)))
    await run(pool, portal)
    assert await names(pool) == {}
    portal.downloaded.clear()
    if listed:
        portal.names = activity_names(("6201", "Activități de test", "2"))

    assert await run(pool, portal) == 2025

    assert await names(pool) == ({6201: "Activități de test"} if listed else {})
    assert [file for file in portal.downloaded if file.endswith(".txt")] == []


async def test_names_that_are_there_are_not_fetched_again(pool, portal):
    portal.add(2025, "WEB_UU_AN2025.txt", table((11, 100)))
    await run(pool, portal)
    portal.names = activity_names(("6201", "Alt nume", "2"))

    await run(pool, portal)

    assert await names(pool) == {6201: "Activități de test"}


async def test_a_refused_list_of_names_says_how_to_take_it(pool, portal, caplog):
    rows = [(f"{code}", "Nume", "2") for code in range(1000, 1010)]
    portal.names = activity_names(*rows)
    portal.add(2025, "WEB_UU_AN2025.txt", table((11, 100)))
    await run(pool, portal)
    portal.names = activity_names(*rows[:2])
    change(portal, 2025, table((11, 200)), title=TITLES[2025])

    await run(pool, portal)

    (warning,) = [r.getMessage() for r in caplog.records if "names of the activities is too small" in r.getMessage()]
    assert "--force" in warning


async def test_what_an_import_before_this_version_lacks(pool, portal):
    assert not await balances.lacks_kept(pool)
    portal.add(2025, "WEB_UU_AN2025.txt", table((11, 100)))
    await run(pool, portal)
    assert not await balances.lacks_kept(pool)

    await pool.execute("UPDATE balance_import SET resources = ARRAY['2025 3 x 2024-01-01T00:00:00']")

    assert await balances.lacks_kept(pool)
