"""The comparison of a company with its industry: looking it up, and showing it."""

import asyncio
import logging
import re

import pytest
from facts import HEALTHY_YEAR, financials
from test_pdf import pages, squashed
from test_report import CUI, build_both, held, soon  # noqa: F401 - a fixture
from test_views import LARGE, failed, make, raw, shown

from company_check import cli, graph, messages, report, watch
from company_check.details import industry_table
from company_check.models import Comparison, Industry, Measure, Older, Report
from company_check.pdf import render_pdf
from company_check.sources import balances
from company_check.texts import TEXTS

# The ones that the fakes replace.
FETCH_INDUSTRY, HAS_INDUSTRIES = balances.fetch_industry, balances.has_industries
MINUS = "\u2212"
NAME = "Transporturi rutiere de mărfuri"
FULL = Industry(
    year=2025,
    caen="4941",
    name=NAME,
    margin=Measure(125, 10, 40, 90, level=4, companies=36197),
    debt_ratio=Measure(800, 300, 550, 800, level=4, companies=35000),
    growth=Measure(-35, -35, 60, 200, level=4, companies=30000),
    revenue_per_employee=Measure(250_000, 150_000, 240_000, 400_000, level=4, companies=29000),
)


def compared(industry: Industry | None = FULL, status: str = "ok", lang: str = "en", **values) -> Report:
    comparison = Comparison(status=status, industry=industry if status == "ok" else None)
    return make(lang=lang, comparison=comparison, **values)


def with_measures(**measures) -> Industry:
    return FULL.model_copy(update=measures)


def test_the_table_in_english():
    table = industry_table(compared(), "en")

    assert table.intro == f"Compared with 36,197 companies with the activity 4941 {NAME}, 2025"
    assert table.header == ["Measure", "Company", "Middle of the industry", "Position"]
    assert table.rows == [
        ["Net margin", "12.5%", "4.0%", "better than about 3 in 4"],
        ["Debt to assets", "80.0%", "55.0%", "worse than about 3 in 4"],
        ["Revenue growth", f"{MINUS}3.5%", "6.0%", "lower than about 3 in 4"],
        ["Revenue per employee", "250,000 lei", "240,000 lei", "about the middle"],
    ]
    assert table.notes == [TEXTS["en"]["industry.note"]]


def test_the_table_in_romanian():
    table = industry_table(compared(lang="ro"), "ro")

    assert table.intro == f"Comparație cu firmele cu activitatea 4941 {NAME}, 2025. Număr de firme: 36.197"
    assert [row[1:] for row in table.rows] == [
        ["12,5%", "4,0%", "mai bună decât la circa 3 din 4"],
        ["80,0%", "55,0%", "mai slab decât la circa 3 din 4"],
        [f"{MINUS}3,5%", "6,0%", "mai mică decât la circa 3 din 4"],
        ["250.000 lei", "240.000 lei", "cam la mijloc"],
    ]


ORDER = ["margin", "debt_ratio", "growth", "revenue_per_employee"]


def only(measure: str, found: Measure) -> Industry:
    """An industry with this measure, and the margin, which every company with a comparison has."""
    return Industry(year=2025, caen="4941", **{"margin": Measure(1), measure: found})


@pytest.mark.parametrize(
    ("measure", "value", "said"),
    [
        ("margin", 90, "better than about 3 in 4"),
        ("margin", 89, "about the middle"),
        ("margin", 11, "about the middle"),
        ("margin", 10, "worse than about 3 in 4"),
        ("debt_ratio", 90, "worse than about 3 in 4"),
        ("debt_ratio", 11, "about the middle"),
        ("debt_ratio", 10, "better than about 3 in 4"),
        ("growth", 90, "higher than about 3 in 4"),
        ("growth", 40, "about the middle"),
        ("growth", 10, "lower than about 3 in 4"),
        ("revenue_per_employee", 91, "higher than about 3 in 4"),
        ("revenue_per_employee", 9, "lower than about 3 in 4"),
    ],
)
def test_each_quartile(measure, value, said):
    industry = only(measure, Measure(value, 10, 40, 90, 4, 100))

    assert industry_table(compared(industry), "en").rows[ORDER.index(measure)][3] == said


@pytest.mark.parametrize("measure", ["margin", "debt_ratio", "growth", "revenue_per_employee"])
def test_a_value_equal_to_all_quartiles_is_about_the_middle(measure):
    industry = only(measure, Measure(0, 0, 0, 0, 4, 100))

    assert industry_table(compared(industry), "en").rows[ORDER.index(measure)][3] == "about the middle"


@pytest.mark.parametrize(
    ("value", "english", "romanian"),
    [
        (10_000, "1,000.0%", "1.000,0%"),
        (10_001, "over 1,000%", "peste 1.000%"),
        (-10_001, f"under {MINUS}1,000%", f"sub {MINUS}1.000%"),
    ],
)
def test_huge_percentages(value, english, romanian):
    report_ = compared(with_measures(margin=Measure(value, 10, 40, 90, 4, 100)))

    assert industry_table(report_, "en").rows[0][1] == english
    assert industry_table(report_, "ro").rows[0][1] == romanian


def test_a_wider_group_is_said_in_its_row():
    industry = with_measures(growth=Measure(-35, -35, 60, 200, level=2, companies=500))

    table = industry_table(compared(industry), "en")

    assert [row[0] for row in table.rows] == [
        "Net margin",
        "Debt to assets",
        "Revenue growth (in 49xx)",
        "Revenue per employee",
    ]
    assert table.intro.startswith("Compared with 36,197 companies with the activity 4941")


def test_the_line_does_not_count_a_wider_group_as_the_activity():
    industry = with_measures(margin=Measure(125, 10, 40, 90, level=3, companies=800))

    table = industry_table(compared(industry), "en")

    assert table.intro == f"Compared with 800 companies in the group 494x, 2025. The company's activity: 4941 {NAME}"
    assert table.rows[0][0] == "Net margin (in 494x)"


def test_without_a_margin_group_the_line_counts_the_first_measure_shown():
    industry = with_measures(margin=Measure(125))

    table = industry_table(compared(industry), "en")

    assert table.intro.startswith("Compared with 35,000 companies with the activity 4941")
    assert table.rows[0] == ["Net margin", "12.5%", "—", "too few companies"]


def test_no_group_at_all():
    industry = Industry(year=2025, caen="4941", margin=Measure(125))

    table = industry_table(compared(industry), "en")

    assert table.intro == "The company's activity: 4941, 2025"
    assert table.rows[0] == ["Net margin", "12.5%", "—", "too few companies"]


def test_an_unknown_name_is_left_out():
    assert industry_table(compared(FULL.model_copy(update={"name": None})), "en").intro == (
        "Compared with 36,197 companies with the activity 4941, 2025"
    )


def test_missing_values_say_why_once():
    industry = with_measures(growth=None, debt_ratio=None, revenue_per_employee=None)

    table = industry_table(compared(industry), "en")

    assert table.rows[1:] == [
        ["Debt to assets", "—", "—", "—"],
        ["Revenue growth", "—", "—", "—"],
        ["Revenue per employee", "—", "—", "—"],
    ]
    assert table.notes == [
        "Debt to assets: the imported data has no assets for 2025.",
        "Revenue growth: the imported data has no revenue for 2024 to compare with.",
        "Revenue per employee: the imported data has no employees for 2025.",
        TEXTS["en"]["industry.note"],
    ]


@pytest.mark.parametrize("measure", ["margin", "debt_ratio"])
@pytest.mark.parametrize("quartiles", [(10, 10, 90), (10, 90, 90)])
def test_a_value_equal_to_the_middle_is_about_the_middle(measure, quartiles):
    industry = only(measure, Measure(quartiles[1], *quartiles, 4, 100))

    assert industry_table(compared(industry), "en").rows[ORDER.index(measure)][3] == "about the middle"


SENTENCES = [
    ("not_imported", "industry.not_imported"),
    ("not_listed", "industry.not_listed"),
    ("failed", "industry.failed"),
]


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize(("status", "key"), SENTENCES)
def test_each_other_case_is_one_sentence(status, key, lang):
    table = industry_table(compared(status=status, lang=lang), lang)

    assert (table.intro, table.rows, table.notes) == ("", [], [TEXTS[lang][key]])


def test_nothing_to_compare_is_one_sentence_and_no_table():
    table = industry_table(compared(Industry(year=2025, caen="4941", name=NAME)), "en")

    assert table.rows == []
    assert table.notes == [TEXTS["en"]["industry.no_revenue"].format(year=2025)]


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_no_text_judges_the_company(lang):
    said = " ".join(text for key, text in TEXTS[lang].items() if key.startswith("industry."))

    assert not re.search(r"\b(good|bad|healthy|safe|bun[ăa]? sau|sănătos|sigur)\b", said, re.IGNORECASE)


# --- The chat, the command line and the PDF ---


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_finances_show_it_after_the_figures_of_the_newest_years(lang):
    message = raw(compared(lang=lang, balance=financials(LARGE)), "finances", lang)

    assert isinstance(message, messages.Rich)
    table = industry_table(compared(lang=lang), lang)
    assert message.count("<table") == 2
    seen = shown(message)
    assert seen.index(table.intro) > seen.index(TEXTS[lang]["finances.results"])
    assert seen.index(table.notes[0]) > seen.index(table.rows[3][3])
    assert seen.index(table.notes[0]) < seen.index(TEXTS[lang]["details.taxes"])


def test_an_older_page_does_not_show_it():
    years = dict.fromkeys(range(2020, 2026), HEALTHY_YEAR)
    result = compared(balance=financials(years).model_copy(update={"older": _older()}))

    assert "Compared with" in raw(result, "finances", "en")
    assert "Compared with" not in raw(result, "finances2", "en")


def _older():
    return Older(facts=[], since=2008)


def test_the_name_of_the_activity_is_escaped():
    message = raw(compared(FULL.model_copy(update={"name": "A <b> & @cineva"})), "finances", "en")

    assert "A &lt;b&gt; &amp; @\u2060cineva" in message


def test_a_report_from_before_says_nothing():
    old = make()

    assert industry_table(old, "en") is None
    assert "industry" not in raw(old, "finances", "en")
    assert TEXTS["en"]["industry.title"] not in cli._report_text(old, "en", details=True)
    assert TEXTS["en"]["industry.title"] not in " ".join(pages(render_pdf(old, "en")))


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_longest_finances_fit_in_a_message(lang):
    wide = {
        name: Measure(-99_999, -99_999, 99_999, 99_999, level=2, companies=999_999)
        for name in ("margin", "debt_ratio", "growth")
    }
    industry = FULL.model_copy(update={"name": "Activități " * 19, **wide, "revenue_per_employee": Measure(10**12)})
    huge = dict.fromkeys(LARGE, {key: value * 1000 for key, value in LARGE[2025].items()})

    message = raw(compared(industry, lang=lang, name="EXEMPLU " * 40, balance=financials(huge)), "finances", lang)

    assert messages.visible_length(message) <= messages.MESSAGE_LIMIT


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_command_line_and_the_pdf_have_it(lang):
    result = compared(lang=lang)
    table = industry_table(result, lang)

    printed = cli._report_text(result, lang, details=True)
    pdf = squashed(" ".join(pages(render_pdf(result, lang))))

    assert TEXTS[lang]["industry.title"] in printed and squashed(TEXTS[lang]["industry.title"]) in pdf
    assert table.intro in printed and table.notes[-1] in printed
    for measure, value, middle, position in table.rows:
        line = next(line for line in printed.splitlines() if line.startswith(f"- {measure}:"))
        assert value in line and middle in line and position in line
        assert squashed(value) in pdf and squashed(middle) in pdf


@pytest.mark.parametrize("status", ["not_imported", "not_listed", "failed"])
def test_the_command_line_and_the_pdf_say_why_not(status):
    result = compared(status=status)
    said = TEXTS["en"][f"industry.{status}"]

    assert said in cli._report_text(result, "en", details=True)
    assert squashed(said) in squashed(" ".join(pages(render_pdf(result, "en"))))


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize("older", [None, Older(facts=[], since=2008, missing=[2010])])
def test_the_chat_has_it_also_without_a_table_of_figures(older, lang):
    sheets = failed("anaf_financials").model_copy(update={"older": older})
    result = compared(lang=lang, balance=sheets)
    table = industry_table(result, lang)

    message = raw(result, "finances", lang)

    assert isinstance(message, messages.Rich) and message.count("<table") == 1
    seen = shown(message)
    source = TEXTS[lang]["source.anaf_financials"]
    assert seen.lower().index(source.lower()) < seen.index(table.intro) < seen.index(table.notes[-1])
    assert seen.index(table.notes[-1]) < seen.index(TEXTS[lang]["details.taxes"])
    assert TEXTS[lang]["report.disclaimer"] in seen
    assert messages.visible_length(message) <= messages.MESSAGE_LIMIT


def test_without_a_table_of_figures_nothing_to_compare_is_said_too():
    result = compared(Industry(year=2025, caen="4941"), balance=failed("anaf_financials"))

    assert TEXTS["en"]["industry.no_revenue"].format(year=2025) in shown(raw(result, "finances", "en"))


@pytest.mark.parametrize("status", ["not_imported", "not_listed", "failed"])
def test_without_a_table_of_figures_no_sentence_says_why_not(status):
    message = raw(compared(status=status, balance=failed("anaf_financials")), "finances", "en")

    assert not isinstance(message, messages.Rich)
    assert TEXTS["en"][f"industry.{status}"] not in shown(message)


# --- The lookup ---


async def built(deps) -> Report:
    async def on_progress(event):
        pass

    return await report.build_report(CUI, "en", deps, on_progress)


@pytest.fixture
def looked_up(monkeypatch):
    """What the lookup gives: set `found` to an industry, None or an error."""

    class Lookup:
        found = FULL
        imported = True

    async def fetch_industry(pool, cui):
        if isinstance(Lookup.found, Exception):
            raise Lookup.found
        return Lookup.found

    async def has_industries(pool):
        return Lookup.imported

    monkeypatch.setattr(graph.balances, "fetch_industry", fetch_industry)
    monkeypatch.setattr(graph.balances, "has_industries", has_industries)
    return Lookup


@pytest.mark.parametrize(
    ("found", "imported", "status"),
    [(FULL, True, "ok"), (None, True, "not_listed"), (None, False, "not_imported")],
)
async def test_a_report_has_the_comparison(deps, looked_up, found, imported, status):
    looked_up.found, looked_up.imported = found, imported

    result = await built(deps)

    assert result.comparison == Comparison(status=status, industry=found)
    assert await report.load_latest(deps.pool, CUI, "en") == result


async def test_an_empty_database_has_no_data_imported(deps, monkeypatch):
    monkeypatch.setattr(graph.balances, "fetch_industry", FETCH_INDUSTRY)
    monkeypatch.setattr(graph.balances, "has_industries", HAS_INDUSTRIES)
    assert (await built(deps)).comparison == Comparison(status="not_imported")


async def test_an_unknown_company_is_not_listed_where_there_are_industries(deps, monkeypatch):
    monkeypatch.setattr(graph.balances, "fetch_industry", FETCH_INDUSTRY)
    monkeypatch.setattr(graph.balances, "has_industries", HAS_INDUSTRIES)
    await deps.pool.execute("INSERT INTO balance_import VALUES ('{2025}', '{}', now())")
    await deps.pool.execute("INSERT INTO industry VALUES (2025, '4941', 'margin', 30, 1, 2, 3)")

    assert (await built(deps)).comparison == Comparison(status="not_listed")


async def hang(*_):
    await asyncio.Event().wait()


@pytest.mark.parametrize("lookup", ["fetch_industry", "has_industries"])
async def test_a_slow_lookup_is_given_up(deps, looked_up, monkeypatch, caplog, lookup):
    looked_up.found = None
    monkeypatch.setattr(graph.balances, lookup, hang)
    monkeypatch.setattr(graph, "_INDUSTRY_TIMEOUT_SECONDS", 0.05)

    result = await asyncio.wait_for(built(deps), 5)

    assert result.comparison == Comparison(status="failed")
    assert "TimeoutError" in caplog.text


async def test_a_cancelled_check_gets_through_the_lookup(deps, monkeypatch):
    looking = asyncio.Event()

    async def fetch_industry(pool, cui):
        looking.set()
        await hang()

    monkeypatch.setattr(graph.balances, "fetch_industry", fetch_industry)
    check = asyncio.create_task(built(deps))
    await asyncio.wait_for(looking.wait(), 5)
    check.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(check, 2)


async def test_a_failed_lookup_is_logged_by_its_kind_and_stops_nothing(deps, looked_up, caplog):
    looked_up.found = OSError("secret words")

    with caplog.at_level(logging.ERROR):
        result = await built(deps)

    assert result.comparison == Comparison(status="failed")
    assert result.risk is not None
    assert "OSError" in caplog.text and "secret words" not in caplog.text


async def test_it_reaches_neither_claude_nor_the_flags_nor_the_risk_nor_a_watch(deps, looked_up, claude):
    looked_up.found = FULL.model_copy(update={"name": "NUME INVENTAT"})
    claude.answers = claude.answers * 2
    result = await built(deps)
    looked_up.found = None
    without = await report.build_report(CUI, "en", deps, _no_progress, force=True)

    for word in ("NUME INVENTAT", "4941", "36197"):
        assert all(word not in str(request) for request in claude.requests)
    assert (result.flags, result.risk, result.sentences) == (without.flags, without.risk, without.sentences)
    assert "comparison" not in watch.first_baseline(result)


async def _no_progress(event):
    pass


async def test_the_preliminary_report_has_it(deps, sources, soon, looked_up):  # noqa: F811
    release = held(sources)
    preliminary = []

    async def on_preliminary(result):
        preliminary.append(result)
        release.set()

    await build_both(deps, on_preliminary)

    assert [result.comparison.industry for result in preliminary] == [FULL]
