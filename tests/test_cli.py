import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from types import SimpleNamespace

import asyncpg
import httpx
import pytest
from facts import (
    HEALTHY_YEAR,
    MORE_FIGURES,
    NOT_OLD,
    OLD,
    OLD_NOTE,
    PERSON,
    SUING,
    TODAY,
    company,
    courts,
    detailed_courts,
    financials,
    healthy,
    registry,
    registry_of,
    represented,
    with_older,
)

from company_check import cli, db
from company_check.db import SchemaError
from company_check.find import Found, InvalidName, Match
from company_check.graph import Progress, mermaid_document
from company_check.models import Company, Flag, Reason, Refusal, Report, Risk, Sentence, SourceResult
from company_check.presentation import OlderOnly
from company_check.sources import funds
from company_check.texts import TEXTS


class FakePool:
    closed = False

    async def close(self):
        self.closed = True


@pytest.fixture
def fakes(monkeypatch):
    pool = FakePool()
    calls = {"pool": pool}

    async def create_pool(settings):
        return pool

    async def init_schema(pool):
        calls["schema"] = True

    async def import_latest(pool, client, force=False):
        calls["force"] = force
        if error := calls.get("error"):
            raise error
        return date(2026, 12, 3)

    monkeypatch.setattr(cli, "Settings", lambda: None)
    monkeypatch.setattr(cli, "create_pool", create_pool)
    monkeypatch.setattr(cli, "init_schema", init_schema)
    monkeypatch.setattr(cli, "import_latest", import_latest)
    return calls


@pytest.mark.parametrize(("argv", "force"), [(["import-onrc"], False), (["import-onrc", "--force"], True)])
def test_import_onrc(fakes, argv, force):
    cli.main(argv)

    assert (fakes["schema"], fakes["force"], fakes["pool"].closed) == (True, force, True)


@pytest.mark.parametrize(
    ("error", "logged"),
    [
        (cli.ImportFailedError("another registry import is running"), "another registry import is running"),
        (OSError("postgresql://user:hunter2@host"), "OSError"),
    ],
)
def test_import_onrc_failure_exits_non_zero_without_leaking(fakes, caplog, error, logged):
    caplog.set_level(logging.INFO)
    fakes["error"] = error

    with pytest.raises(SystemExit) as exit_info:
        cli.main(["import-onrc"])

    assert exit_info.value.code == 1
    assert logged in caplog.text
    assert "hunter2" not in caplog.text
    assert fakes["pool"].closed


@pytest.mark.parametrize("force", [False, True])
def test_import_contracts(fakes, monkeypatch, force):
    async def import_latest(pool, client, force=False):
        fakes["contracts"] = force
        return "2026-Q3"

    monkeypatch.setattr(cli.seap, "import_latest", import_latest)

    cli.main(["import-contracts", *(["--force"] if force else [])])

    assert (fakes["schema"], fakes["contracts"], fakes["pool"].closed) == (True, force, True)
    # Not the registry.
    assert "force" not in fakes


@pytest.mark.parametrize("force", [False, True])
def test_import_eu_funds(fakes, monkeypatch, force):
    async def import_latest(pool, client, force=False):
        fakes["funds"] = force
        return date(2025, 8, 31)

    monkeypatch.setattr(funds, "import_latest", import_latest)

    cli.main(["import-eu-funds", *(["--force"] if force else [])])

    assert (fakes["schema"], fakes["funds"], fakes["pool"].closed) == (True, force, True)
    assert "force" not in fakes


@pytest.mark.parametrize("force", [False, True])
def test_import_sanctions(fakes, monkeypatch, force):
    async def import_latest(pool, client, force=False):
        fakes["sanctions"] = force
        return date(2026, 12, 18)

    monkeypatch.setattr(cli.sanctions, "import_latest", import_latest)

    cli.main(["import-sanctions", *(["--force"] if force else [])])

    assert (fakes["schema"], fakes["sanctions"], fakes["pool"].closed) == (True, force, True)
    assert "force" not in fakes


@pytest.mark.parametrize("force", [False, True])
def test_import_balances(fakes, monkeypatch, force):
    async def import_latest(pool, client, force=False):
        fakes["balances"] = force
        return 2023

    monkeypatch.setattr(cli.balances, "import_latest", import_latest)

    cli.main(["import-balances", *(["--force"] if force else [])])

    assert (fakes["schema"], fakes["balances"], fakes["pool"].closed) == (True, force, True)
    assert "force" not in fakes


async def test_import_eu_funds_says_that_the_registry_must_be_imported_first(
    pool, database_arguments, monkeypatch, caplog
):
    async def create_pool(settings):
        return await asyncpg.create_pool(**database_arguments, min_size=1, max_size=2)

    monkeypatch.setattr(cli, "Settings", lambda: None)
    monkeypatch.setattr(cli, "create_pool", create_pool)

    assert await asyncio.to_thread(exit_code, ["import-eu-funds"]) == 1

    assert "the trade registry must be imported first, with company-check import-onrc" in caplog.text


def test_the_reason_the_tables_cannot_be_created_is_shown(fakes, monkeypatch, caplog):
    async def init_schema(pool):
        raise SchemaError("the extension pg_trgm could not be added")

    monkeypatch.setattr(cli, "init_schema", init_schema)

    assert exit_code(["import-onrc"]) == 1

    assert "the extension pg_trgm could not be added" in caplog.text


async def test_an_import_error_that_quotes_a_representative_is_not_logged(
    pool, database_arguments, monkeypatch, caplog
):
    async def create_pool(settings):
        return await asyncpg.create_pool(**database_arguments, min_size=1, max_size=2)

    async def import_latest(pool, client, force=False):
        await pool.execute("INSERT INTO onrc_representative VALUES (1, 'PERSOANA SECRETA', NULL)")

    monkeypatch.setattr(cli, "Settings", lambda: None)
    monkeypatch.setattr(cli, "create_pool", create_pool)
    monkeypatch.setattr(cli, "import_latest", import_latest)
    caplog.set_level(logging.DEBUG)

    assert await asyncio.to_thread(exit_code, ["import-onrc"]) == 1

    assert "NotNullViolationError" in caplog.text and "SECRETA" not in caplog.text


# --- find ---

FOUND = Found(
    date(2026, 12, 3),
    [
        Match(14399840, "ZARVON\x1b SRL", "J40/1/1997", struck_off=False, same=True, county="B"),
        Match(1590082, "ZARVON TRANS SRL", "J40/2/1997", struck_off=True, same=False),
    ],
    more=True,
)


@pytest.fixture
def find(fakes, monkeypatch):
    fakes["found"] = FOUND

    async def find_companies(pool, text):
        fakes["text"] = text
        if isinstance(fakes["found"], Exception):
            raise fakes["found"]
        return fakes["found"]

    monkeypatch.setattr(cli, "find_companies", find_companies)
    return fakes


def test_find_lists_the_companies(find, capsys):
    cli.main(["find", "zarvon", "srl"])

    assert find["text"] == "zarvon srl"
    assert find["schema"] and find["pool"].closed
    out = capsys.readouterr().out
    assert "ZARVON  SRL, B, CUI 14399840, J40/1/1997\n" in out
    assert "ZARVON TRANS SRL, CUI 1590082, J40/2/1997, struck off\n" in out
    assert cli.TEXTS["en"]["find.more"] in out
    assert "3 December 2026" in out and "CC BY 4.0" in out


@pytest.mark.parametrize(
    ("found", "key", "code"),
    [
        (Found(date(2026, 12, 3), [], False), "find.none", 1),
        (None, "find.not_imported", 1),
        (InvalidName(), "find.length", 2),
    ],
)
def test_find_explains_why_there_is_nothing(find, capsys, found, key, code):
    find["found"] = found

    assert exit_code(["find", "zarvon", "--lang", "ro"]) == code

    assert cli.TEXTS["ro"][key].format(date="03.12.2026") in capsys.readouterr().out


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize("matches", [FOUND.matches, []])
def test_find_says_that_the_registry_data_is_old(find, monkeypatch, capsys, matches, lang):
    monkeypatch.setattr(cli, "bucharest_today", lambda: TODAY)
    said = []
    for day in (OLD, NOT_OLD):
        find["found"] = Found(day, matches, False)
        exit_code(["find", "zarvon", "--lang", lang])
        said.append(OLD_NOTE[lang] in capsys.readouterr().out)

    assert said == [True, False]


def test_find_failure_does_not_leak(find, caplog):
    find["found"] = OSError("zarvon hunter2")

    assert exit_code(["find", "zarvon"]) == 1

    assert "find failed: OSError" in caplog.text and "hunter2" not in caplog.text


@pytest.mark.parametrize(
    ("command", "said"),
    [
        ("import-onrc", "this date, or newer ones"),
        ("import-contracts", "or newer ones"),
        ("import-eu-funds", "cannot be read now"),
        ("import-sanctions", "older or much shorter"),
        ("import-balances", "much smaller"),
    ],
)
def test_the_help_says_all_that_force_accepts(capsys, command, said):
    with pytest.raises(SystemExit):
        cli.main([command, "--help"])
    assert said in " ".join(capsys.readouterr().out.split())


def test_without_a_command_prints_help(capsys):
    cli.main([])

    assert "import-onrc" in capsys.readouterr().out


def exit_code(argv: list[str]) -> int:
    try:
        cli.main(argv)
    except SystemExit as error:
        return error.code
    return 0


async def test_a_second_import_fails_promptly(pool, database_arguments, monkeypatch, caplog):
    """The first import holds the lock and has uncommitted writes."""

    def no_network(request):
        raise AssertionError("the second import must not download anything")

    async def create_pool(settings):
        return await asyncpg.create_pool(**database_arguments, min_size=1, max_size=2)

    client = httpx.AsyncClient(transport=httpx.MockTransport(no_network))
    monkeypatch.setattr(cli, "httpx", SimpleNamespace(AsyncClient=lambda: client))
    monkeypatch.setattr(cli, "Settings", lambda: None)
    monkeypatch.setattr(cli, "create_pool", create_pool)
    caplog.set_level(logging.INFO)

    async with pool.acquire() as first, first.transaction():
        await first.execute("SELECT pg_advisory_xact_lock($1)", db.REGISTRY_LOCK)
        await first.execute("DELETE FROM onrc_company")
        await first.execute("INSERT INTO onrc_company VALUES (1, 'J40/1/2000', NULL)")

        # In a thread, because the command runs its own event loop.
        assert await asyncio.wait_for(asyncio.to_thread(exit_code, ["import-onrc"]), 5) == 1

    assert "another registry import is running" in caplog.text


# --- check ---

REPORT = Report(
    company=Company(cui=14399840, name="EXEMPLU SRL", reg_no="J40/1/1997", is_legal_entity=True),
    results=[
        company(),
        SourceResult(source="anaf_financials", status="ok", facts=[], partial=True),
        SourceResult(source="courts", status="failed", facts=[]),
        registry((1048, "funcțiune")),
    ],
    flags=[Flag(code="net_loss", severity="warning", fact_ids=[])],
    sentences=[Sentence(text="The first sentence.", fact_ids=[])],
    # Still the day before in UTC, already the next in Romania.
    created_at=datetime(2026, 12, 22, 23, tzinfo=UTC),
)


@pytest.fixture
def check(monkeypatch):
    calls = {"outcome": REPORT, "closed": False}

    @asynccontextmanager
    async def open_deps():
        try:
            yield "deps"
        finally:
            calls["closed"] = True

    async def build_report(cui, lang, deps, on_progress, force=False):
        calls["args"] = (cui, lang, deps, force)
        if isinstance(calls["outcome"], Exception):
            raise calls["outcome"]
        await on_progress(Progress("anaf_company", "ok"))
        await on_progress(Progress("courts", "failed"))
        return calls["outcome"]

    monkeypatch.setattr(cli, "open_deps", open_deps)
    monkeypatch.setattr(cli, "build_report", build_report)
    return calls


def test_check_prints_progress_and_the_report(check, capsys):
    cli.main(["check", "RO14399840"])

    assert check["args"] == (14399840, "en", "deps", False)
    assert check["closed"]
    out = capsys.readouterr().out
    in_order = [
        "ANAF company status: checked",
        "Court cases: could not be checked",
        "EXEMPLU SRL",
        "CUI 14399840, J40/1/1997",
        "The first sentence.",
        "Net loss: The newest balance sheet found shows a net loss.",
        "ANAF company status: checked",
        "https://source.example/page (retrieved 23 December 2026)",
        "ANAF balance sheets: checked only in part",
        "Trade registry statuses: checked",
        "https://source.example/page (retrieved 23 December 2026, data of 3 December 2026)",
        "Informational only. Based on public data; verify before deciding.",
    ]
    position = 0
    for text in in_order:
        assert text in out[position:], text
        position = out.index(text, position)


def test_check_prints_the_details_only_when_asked(check, capsys):
    results = [detailed_courts(), registry((1048, "funcțiune")).model_copy(update={"representatives": represented()})]
    results = [company(), financials({2025: HEALTHY_YEAR | MORE_FIGURES}), *results]
    check["outcome"] = REPORT.model_copy(update={"results": results})
    cli.main(["check", "14399840"])
    assert SUING not in capsys.readouterr().out

    cli.main(["check", "14399840", "--details"])

    out = capsys.readouterr().out
    for text in ("Cash: 101,500 (2025)", f"- {SUING}: cases: 2", f"- {PERSON}: administrator", "anaf.ro/restante"):
        assert text in out
    assert out.rstrip().endswith("verify before deciding.")


def test_check_accepts_a_labelled_cui(check):
    cli.main(["check", "CUI: RO-14.399.840"])

    assert check["args"][0] == 14399840


def test_check_in_romanian_and_forced(check, capsys):
    cli.main(["check", "14399840", "--lang", "ro", "--force"])

    assert check["args"] == (14399840, "ro", "deps", True)
    out = capsys.readouterr().out
    assert "Dosarele din instanțe: nu s-au putut verifica\n" in out
    assert "(preluat la 23.12.2026, date din 03.12.2026)" in out
    assert "Doar cu scop informativ." in out


def test_check_without_flags_says_so(check, capsys):
    check["outcome"] = REPORT.model_copy(update={"flags": [], "results": healthy()})
    cli.main(["check", "14399840"])
    assert "Warning flags\n- none\n" in capsys.readouterr().out

    check["outcome"] = REPORT.model_copy(update={"flags": []})
    cli.main(["check", "14399840"])
    assert f"Warning flags\n- {cli.TEXTS['en']['report.no_flags.gaps']}\n" in capsys.readouterr().out


@pytest.mark.parametrize("reason", ["not_found", "not_legal_entity", "unavailable", "daily_limit"])
def test_check_explains_a_refusal(check, capsys, reason):
    check["outcome"] = Refusal(reason=reason)

    assert exit_code(["check", "14399840"]) == 1

    assert cli.TEXTS["en"][f"refusal.{reason}"] in capsys.readouterr().out


@pytest.mark.parametrize(("text", "reason"), [("abc", "format"), ("14399841", "check_digit")])
def test_check_explains_a_bad_cui_without_connecting(check, capsys, text, reason):
    assert exit_code(["check", text, "--lang", "ro"]) == 2

    assert cli.TEXTS["ro"][f"cui.{reason}"] in capsys.readouterr().out
    assert "args" not in check


def test_check_failure_exits_non_zero_without_leaking(check, caplog):
    check["outcome"] = OSError("postgresql://user:hunter2@host")

    assert exit_code(["check", "14399840"]) == 1

    assert "check failed: OSError" in caplog.text
    assert "hunter2" not in caplog.text
    assert check["closed"]


def test_graph_prints_the_diagram_document(capsys):
    cli.main(["graph"])

    assert capsys.readouterr().out == mermaid_document()


@pytest.mark.parametrize(
    "hostile",
    ["\x1b[2J", "\x9b31m", "\nSources", "\r", "\u202e", "\u2028"],
    ids=["escape", "C1 control", "newline", "carriage return", "bidi override", "line separator"],
)
def test_check_strips_control_characters_from_source_text(check, capsys, hostile):
    name = f"EVIL{hostile}SRL"
    check["outcome"] = REPORT.model_copy(
        update={
            "company": REPORT.company.model_copy(update={"name": name, "reg_no": name}),
            "sentences": [Sentence(text=name, fact_ids=[])],
            "results": [SourceResult(source="registry", status="ok", facts=[], url=name)],
        }
    )

    cli.main(["check", "14399840"])

    out = capsys.readouterr().out
    if hostile[0] != "\n":
        assert hostile[0] not in out
    # Each value stays whole on its own line.
    assert sum("EVIL" in line and "SRL" in line for line in out.split("\n")) == 4


def test_check_shows_where_a_source_without_facts_looked(check, capsys):
    check["outcome"] = REPORT.model_copy(
        update={
            "results": [
                SourceResult(
                    source="registry",
                    status="not_found",
                    facts=[],
                    url="https://data.gov.ro/dataset/x",
                    retrieved_at=datetime(2026, 12, 4, 10, tzinfo=UTC),
                    as_of=date(2026, 12, 3),
                )
            ]
        }
    )

    cli.main(["check", "14399840"])

    line = "  https://data.gov.ro/dataset/x (retrieved 4 December 2026, data of 3 December 2026)"
    assert line in capsys.readouterr().out


@pytest.mark.parametrize(("lang", "said"), [("en", "retrieved 5 November 2026"), ("ro", "preluat la 05.11.2026")])
def test_check_names_the_source_of_the_imported_years(check, capsys, lang, said):
    sheets = with_older(financials({2025: HEALTHY_YEAR}), imported=(2012, 2022), asked=(2019,))
    check["outcome"] = REPORT.model_copy(update={"results": [company(), sheets]})

    cli.main(["check", "14399840", "--lang", lang])

    out = capsys.readouterr().out
    assert f"\n  https://data.gov.ro/dataset/bilant_2022 ({said})\n" in out
    assert out.count("data.gov.ro") == 1


@pytest.mark.parametrize("older", [{}, {"asked": (2019,)}])
def test_check_without_imported_years_is_as_before(check, capsys, older):
    printed = []
    sheets = financials({2025: HEALTHY_YEAR})
    for result in (sheets, with_older(sheets, **older)):
        check["outcome"] = REPORT.model_copy(update={"results": [company(), result]})
        cli.main(["check", "14399840"])
        printed.append(capsys.readouterr().out)

    assert printed[0] == printed[1]


ONLY_OLDER = {
    "en": "ANAF balance sheets: none found for 2023–2025, the newest one found is from 2019",
    "ro": "Bilanțurile de la ANAF: niciunul găsit pentru 2023–2025, cel mai nou găsit este din 2019",
}


@pytest.mark.parametrize("details", [[], ["--details"]])
@pytest.mark.parametrize("lang", ["ro", "en"])
def test_check_does_not_call_older_balance_sheets_no_data(check, capsys, lang, details):
    sheets = with_older(financials({}), asked=(2019,))
    check["outcome"] = REPORT.model_copy(update={"results": [company(), sheets, courts(), registry((1048, "a"))]})

    cli.main(["check", "14399840", "--lang", lang, *details])

    out = capsys.readouterr().out
    assert f"- {ONLY_OLDER[lang]}\n" in out
    assert cli.TEXTS[lang]["status.many.not_found"] not in out
    if details:
        # Under the balance sheets and the ratios too.
        assert out.count(ONLY_OLDER[lang]) == 3


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_check_progress_does_not_call_older_balance_sheets_no_data(check, capsys, monkeypatch, lang):
    async def build_report(cui, lang, deps, on_progress, force=False):
        await on_progress(Progress("anaf_financials", "not_found", OlderOnly(2023, 2025, 2019)))
        return REPORT

    monkeypatch.setattr(cli, "build_report", build_report)

    cli.main(["check", "14399840", "--lang", lang])

    assert capsys.readouterr().out.startswith(f"{ONLY_OLDER[lang]}\n")


def test_check_names_the_older_years_that_could_not_be_checked(check, capsys):
    sheets = with_older(financials({2025: HEALTHY_YEAR}), asked=(2019,))
    sheets = sheets.model_copy(update={"older": sheets.older.model_copy(update={"missing": [2008, 2009, 2015]})})
    check["outcome"] = REPORT.model_copy(update={"results": [company(), sheets]})

    cli.main(["check", "14399840"])

    out = capsys.readouterr().out
    assert "  The years 2008–2009 could not be checked.\n  The balance sheet for 2015 could not be checked.\n" in out


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_check_says_that_the_registry_data_is_old(check, capsys, lang):
    said = []
    for day in (OLD, NOT_OLD):
        check["outcome"] = REPORT.model_copy(update={"results": [company(), registry_of(day)]})
        cli.main(["check", "14399840", "--lang", lang])
        said.append(f"  {OLD_NOTE[lang]}\n" in capsys.readouterr().out)

    assert said == [True, False]


def test_bot_runs_until_stopped(monkeypatch):
    ran = []

    async def run_bot():
        ran.append(True)

    monkeypatch.setattr(cli, "run_bot", run_bot)

    cli.main(["bot"])

    assert ran == [True]
    assert logging.getLogger("httpx").level == logging.WARNING


@pytest.mark.parametrize(
    ("lang", "line"),
    [("en", "🟠 Insolvency risk: medium · 1 risk sign"), ("ro", "🟠 Risc de insolvență: mediu · 1 semn de risc")],
)
def test_check_prints_the_risk_level_and_with_details_its_section(check, capsys, lang, line):
    risk = Risk(level="medium", points=3, reasons=[Reason(code="no_balance_sheet", year=2025)])
    check["outcome"] = REPORT.model_copy(update={"risk": risk})

    cli.main(["check", "14399840", "--lang", lang])
    out = capsys.readouterr().out
    assert f"\n{line}\n" in out and TEXTS[lang]["risk.limits"] not in out

    cli.main(["check", "14399840", "--lang", lang, "--details"])
    out = capsys.readouterr().out
    assert f"\n{TEXTS[lang]['section.risk']}\n" in out and TEXTS[lang]["risk.limits"] in out


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_check_explains_a_state_from_a_court_case_only_once(check, capsys, lang):
    risk = Risk(level="state", points=0, reasons=[Reason(code="insolvency_case")])
    flag = Flag(code="insolvency_case", severity="serious", fact_ids=[])
    check["outcome"] = REPORT.model_copy(update={"risk": risk, "flags": [flag]})
    title, explanation = (TEXTS[lang][f"flag.insolvency_case.{part}"] for part in ("title", "explanation"))

    cli.main(["check", "14399840", "--lang", lang, "--details"])

    out = capsys.readouterr().out
    # The flags, right above the details, have the explanation.
    assert out.count(explanation) == 1
    assert out.count(f"{TEXTS[lang]['risk.state_line']}: {title}") == 2
