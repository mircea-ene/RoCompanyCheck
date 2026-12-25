import html
import re
from datetime import UTC, date, datetime

import pytest
from facts import (
    CREDITOR,
    HEALTHY_YEAR,
    MORE_FIGURES,
    NOT_OLD,
    OLD,
    OLD_NOTE,
    PERSON,
    SUING,
    SUING_PERSON,
    TODAY,
    award,
    company,
    contracts,
    courts,
    detailed_courts,
    eu_award,
    eu_funds,
    fact,
    financials,
    own_case,
    project,
    registry,
    registry_of,
    represented,
    sanctions,
    tenders,
    vies,
    won,
)
from fakes import CUI

from company_check import messages, views
from company_check.models import (
    CategoryCount,
    Company,
    CourtParty,
    Older,
    Report,
    Representative,
    SourceResult,
)
from company_check.rules import evaluate
from company_check.summary import template_summary
from company_check.texts import TEXTS

YEAR = HEALTHY_YEAR | MORE_FIGURES
HOSTILE = 'SC <a href="x">@someone</a> www.evil.com #tag /start $USD 0722 123 456 & \x1b\u202eCO SRL'
MINUS = "\u2212"


def failed(source) -> SourceResult:
    return SourceResult(source=source, status="failed", facts=[])


def make(
    balance=None,
    cases=None,
    people=None,
    registered=None,
    name="EXEMPLU SRL",
    lang="en",
    vat=None,
    tax=None,
    seap=None,
    ted=None,
    funds=None,
    listed=None,
    **values,
) -> Report:
    registered = registered or registry((1048, "funcțiune"))
    results = [
        tax or company(name=name),
        balance or financials({2024: YEAR, 2025: YEAR}),
        cases or courts(),
        registered.model_copy(update={"representatives": people or represented()}),
        vat or vies(),
        seap or contracts(),
        ted or tenders(),
        funds or eu_funds(),
        listed or sanctions(),
    ]
    flags = evaluate(results, TODAY)
    values = {
        "company": Company(cui=CUI, name=name, reg_no="J2002000372404", is_legal_entity=True),
        "results": results,
        "flags": flags,
        "sentences": template_summary(results, flags, lang),
        "created_at": datetime(2026, 12, 23, 10, tzinfo=UTC),
    } | values
    return Report(**values)


def shown(text: str) -> str:
    """What the reader sees: no tags, no entities, none of the invisible joiners."""
    return html.unescape(re.sub(r"<[^>]+>", "", text)).replace("\u2060", "")


def raw(report: Report, section: str, lang="en") -> str:
    """The section as the one message it must fit in."""
    (message,) = messages.split(views.view(report, section, lang))
    return message


def read(report: Report, section: str, lang="en") -> str:
    return shown(raw(report, section, lang))


# --- The report ---


def test_the_report_in_romanian_looks_as_agreed():
    before = {
        "net_revenue": 8_979_000_000,
        "net_profit": 0,
        "net_loss": 191_000_000,
        "total_equity": 2_400_000_000,
        "total_debt": 2_324_000_000,
    }
    after = {
        "net_revenue": 8_710_000_000,
        "net_profit": 0,
        "net_loss": 370_653_000,
        "total_equity": 2_040_000_000,
        "total_debt": 2_510_000_000,
    }
    cases = detailed_courts(against=73, started=115)

    text = raw(make(financials({2024: before, 2025: after}), cases, lang="ro"), "brief", "ro").replace("\u2060", "")

    assert text.startswith(
        "🏢 <b>EXEMPLU SRL</b>\n"
        "CUI <code>14399840</code> · J2002000372404\n"
        "\n"
        "🟠 Pierdere netă\n"
        "\n"
        "📊 <b>2025 față de 2024</b>\n"
        f"Cifra de afaceri: 8.710.000.000 lei · {MINUS}3%\n"
        "Pierdere netă: 370.653.000 lei · +94%\n"
        f"Capitaluri proprii: 2.040.000.000 lei · {MINUS}15%\n"
        "Datorii totale: 2.510.000.000 lei · +8%\n"
        "\n"
        "⚖️ <b>Dosare:</b> 7 (după nume, din 23.12.2023)\n"
        "Împotriva companiei: 73 · Pornite de companie: 115\n"
        "\n"
        "📝 <b>Rezumat</b>\n"
        "<blockquote expandable>• "
    )
    assert text.endswith(
        "</blockquote>\n\n<i>Verificat la 23.12.2026 · Doar cu scop informativ. "
        "Bazat pe date publice; verificați înainte de a decide.</i>"
    )


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_report_has_every_flag_and_sentence(lang):
    bad = YEAR | {"net_profit": 0, "net_loss": 5, "total_equity": -9}
    report = make(financials({2025: bad}), courts(own_case("2025-05-05")), registered=registry((1070, "x")), lang=lang)

    text = read(report, "brief", lang)

    marks = [line[0] for line in text.splitlines() if line[:1] in "🔴🟠🔵" and line]
    assert marks == ["🔴", "🔴", "🟠", "🟠"]
    for flag in report.flags:
        assert TEXTS[lang][f"flag.{flag.code}.title"] in text
    for sentence in report.sentences:
        assert f"• {sentence.text}" in text
    assert "✅" not in text and "⚠️" not in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_a_check_mark_only_when_everything_was_checked_and_nothing_flagged(lang):
    texts = TEXTS[lang]
    assert f"✅ {texts['report.flags']}: {texts['report.no_flags']}\n" in read(make(lang=lang), "brief", lang)

    partly = [
        ("gaps.failed", "source.registry", {"registered": failed("registry")}),
        ("gaps.failed", "source.anaf_financials", {"balance": failed("anaf_financials")}),
        ("gaps.partial", "source.courts", {"cases": courts(partial=True)}),
        ("gaps.failed", "gaps.people", {"people": represented("failed", people=[])}),
        ("gaps.failed", "gaps.people", {"people": represented("not_imported", people=[])}),
    ]
    for gap, source, values in partly:
        text = read(make(**values, lang=lang), "brief", lang)
        assert "✅" not in text, source
        assert f"⚠️ {texts['report.flags']}: {texts['report.no_flags.gaps']}\n" in text
        assert f"⚠️ {texts[gap].format(sources=texts[source])}\n" in text


def test_what_was_not_checked_is_named_beside_flags_too():
    loss = YEAR | {"net_profit": 0, "net_loss": 5}
    report = make(financials({2025: loss}), failed("courts"), registered=failed("registry"))

    text = read(report, "brief")

    assert "🟠 Net loss\n⚠️ Could not be checked: court cases, trade registry statuses\n" in text
    assert "Flags:" not in text and "✅" not in text and "Court cases:" not in text


def key_figures(years: dict[int, dict], lang="en") -> list[str]:
    text = read(make(financials(years), lang=lang), "brief", lang)
    block = next((part for part in text.split("\n\n") if part.startswith("📊")), "")
    return block.splitlines()


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ({"net_profit": 9}, {"net_loss": 5}, "Net loss: 5 lei · profit in 2024"),
        ({"net_loss": 9}, {"net_profit": 5}, "Net profit: 5 lei · loss in 2024"),
        ({"net_profit": 0, "net_loss": 0}, {"net_profit": 5, "net_loss": 0}, "Net profit: 5 lei"),
        ({"net_profit": 5}, {"net_profit": 0, "net_loss": 0}, f"Net profit: 0 lei · {MINUS}100%"),
        ({"net_loss": 100}, {"net_loss": 50}, f"Net loss: 50 lei · {MINUS}50%"),
        ({"total_equity": -9}, {"total_equity": 5}, "Total equity: 5 lei"),
        ({"total_equity": 0}, {"total_equity": 5}, "Total equity: 5 lei"),
        ({"total_equity": 10}, {"total_equity": -5}, f"Total equity: {MINUS}5 lei · {MINUS}150%"),
        ({"total_debt": 1}, {"total_debt": 9_000}, "Total debt: 9,000 lei · >999%"),
        ({"net_revenue": 1_000}, {"net_revenue": 1_001}, "Revenue: 1,001 lei · 0%"),
        ({}, {"net_revenue": 7}, "Revenue: 7 lei"),
    ],
)
def test_a_key_figure_and_its_change(before, after, expected):
    _, line = key_figures({2024: before, 2025: after})
    assert line == expected


def test_the_percentages_are_escaped():
    text = raw(make(financials({2024: {"total_equity": 1}, 2025: {"total_equity": -90_000}})), "brief")
    assert f"&lt;{MINUS}999%" in text


def test_years_are_compared_only_if_they_follow_each_other():
    assert key_figures({2023: YEAR, 2025: YEAR})[:2] == ["📊 Balance sheet for 2025", "Revenue: 1,000,000 lei"]
    assert key_figures({2025: YEAR}, "ro")[:2] == ["📊 Bilanțul din 2025", "Cifra de afaceri: 1.000.000 lei"]
    assert key_figures({2024: YEAR, 2025: YEAR})[:2] == ["📊 2025 compared with 2024", "Revenue: 1,000,000 lei · 0%"]
    # With nothing to compare, the title does not promise it.
    assert key_figures({2024: {"employees": 3}, 2025: YEAR})[0] == "📊 Balance sheet for 2025"


def test_balance_sheets_that_do_not_exist_or_lack_the_key_figures():
    assert "📊 ANAF balance sheets: no data found\n" in read(make(financials({})), "brief")
    assert "📊" not in read(make(financials({2025: {"employees": 3}})), "brief")


def test_the_cases_in_the_report():
    text = read(make(cases=courts(own_case("2025-05-05"), partial=True)), "brief")
    assert "⚖️ Court cases: 1 (matched by name, since 23 December 2023)\n" in text
    assert "Checked only in part: there may be more.\n" in text
    # A report from before the overview still has the number.
    old = courts(own_case("2025-05-05")).model_copy(update={"overview": None})
    assert "⚖️ Court cases: 1 " in read(make(cases=old), "brief")
    # Without cases there is nothing to divide.
    assert "Against the company" not in read(make(), "brief")


def test_a_very_long_summary_stays_in_one_message():
    statuses = [(2000 + n, f"stare {n} " + "😀 cuvânt & <x> " * 60) for n in range(30)]
    report = make(name="N" * 9000, registered=registry(*statuses))
    many = report.model_copy(update={"sentences": report.sentences * 9})

    text = raw(many, "brief")

    assert "The rest is in the PDF.</blockquote>" in text
    assert text.count("<blockquote") == text.count("</blockquote>") == 1
    assert "Informational only." in text


def partly(years: dict[int, dict]) -> SourceResult:
    return financials(years, partial=True)


@pytest.mark.parametrize(
    ("years", "english", "romanian"),
    [
        ((2023, 2024), "The balance sheet for 2025 could not be checked.", "Bilanțul din 2025 nu s-a putut verifica."),
        (
            (2024,),
            "At least one of these years could not be checked: 2023, 2025.",
            "Cel puțin unul dintre acești ani nu s-a putut verifica: 2023, 2025.",
        ),
    ],
)
def test_older_figures_do_not_pass_for_the_newest(years, english, romanian):
    for lang, said in (("en", english), ("ro", romanian)):
        report = make(partly(dict.fromkeys(years, YEAR)), lang=lang)
        assert f"<br>⚠️ {said}</p>" in raw(report, "finances", lang)
        (block,) = [part for part in read(report, "brief", lang).split("\n\n") if part.startswith("📊")]
        assert block.endswith(f"\n⚠️ {said}")


def test_an_older_year_that_failed_is_said_only_in_the_finances():
    report = make(partly({2024: YEAR, 2025: YEAR}))
    said = "⚠️ The balance sheet for 2023 could not be checked."
    assert said in read(report, "finances") and said not in read(report, "brief")
    # With all years there, it is not known which one failed.
    every = make(partly({2023: YEAR, 2024: YEAR, 2025: YEAR}))
    assert "⚠️ Not every year could be checked." in read(every, "finances")
    # A year without a balance sheet is no failure.
    assert "⚠️" not in read(make(financials({2024: YEAR})), "finances")


def test_the_change_of_the_revenue_does_not_contradict_its_flag():
    falling = {2024: YEAR | {"net_revenue": 1_000_000}, 2025: YEAR | {"net_revenue": 696_000}}
    text = read(make(financials(falling), lang="ro"), "brief", "ro")
    assert "scăzut cu peste 30%" in text and f"696.000 lei · {MINUS}30,4%\n" in text


# --- Finances ---


def table(years: dict[int, dict], lang="en") -> list[list[str]]:
    """The cells of the table of the finances as the reader sees them, row by row."""
    text = raw(make(financials(years), lang=lang), "finances", lang)
    return [
        [shown(cell) for cell in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", line)]
        for line in re.findall(r"<tr>(.*?)</tr>", text)
    ]


def rows(years: dict[int, dict], lang="en") -> dict[str, tuple[str, ...]]:
    """The rows with figures by label."""
    return {label: tuple(cells) for label, *cells in table(years, lang)[1:] if cells}


def row(key: str, *values: int | None, lang="en") -> tuple[str, ...] | None:
    """What the row says for these values in the years up to 2025."""
    label = TEXTS[lang][f"finances.{key}"]
    first = 2026 - len(values)
    years = {first + n: {"employees": 7} | ({} if v is None else {key: v}) for n, v in enumerate(values)}
    return rows(years, lang).get(label)


LARGE = {
    2023: {
        "net_revenue": 7_720_000_000,
        "total_income": 7_820_000_000,
        "total_expenses": 7_680_000_000,
        "net_profit": 119_100_000,
        "net_loss": 0,
        "fixed_assets": 1_900_000_000,
        "current_assets": 2_000_000_000,
        "inventories": 1_200_000_000,
        "receivables": 800_000_000,
        "cash": 94_000_000,
        "total_equity": 1_800_000_000,
        "total_debt": 2_160_000_000,
        "employees": 3231,
    }
}
LARGE[2024] = LARGE[2023] | {"net_revenue": 8_990_000_000, "net_profit": 0, "net_loss": 191_500_000}
LARGE[2025] = LARGE[2024] | {"net_revenue": 8_710_000_000, "net_loss": 370_653_210, "employees": 2889}


def test_the_finances_are_a_table_with_whole_amounts():
    assert table(LARGE) == [
        ["Amounts in lei", "2023", "2024", "2025"],
        ["Results"],
        ["Revenue", "7,720,000,000", "8,990,000,000", "8,710,000,000"],
        ["Total income", "7,820,000,000", "7,820,000,000", "7,820,000,000"],
        ["Total expenses", "7,680,000,000", "7,680,000,000", "7,680,000,000"],
        ["Net result", "119,100,000", f"{MINUS}191,500,000", f"{MINUS}370,653,210"],
        ["What it owns"],
        ["Fixed assets", "1,900,000,000", "1,900,000,000", "1,900,000,000"],
        ["Current assets", "2,000,000,000", "2,000,000,000", "2,000,000,000"],
        ["• Stock", "1,200,000,000", "1,200,000,000", "1,200,000,000"],
        ["• Receivables", "800,000,000", "800,000,000", "800,000,000"],
        ["• Cash and bank", "94,000,000", "94,000,000", "94,000,000"],
        ["How it is financed"],
        ["Equity", "1,800,000,000", "1,800,000,000", "1,800,000,000"],
        ["Debt", "2,160,000,000", "2,160,000,000", "2,160,000,000"],
        ["Ratios and staff"],
        ["Debt / equity", "1.20x", "1.20x", "1.20x"],
        ["Current assets / debt", "0.93x", "0.93x", "0.93x"],
        ["Employees (average)", "3,231", "3,231", "2,889"],
    ]


def test_the_finances_of_one_year_in_romanian():
    found = table({2025: LARGE[2025]}, "ro")
    assert found[:3] == [["Sume în lei", "2025"], ["Rezultate"], ["Cifra de afaceri", "8.710.000.000"]]
    assert ["Rezultat net", f"{MINUS}370.653.210"] in found and ["Salariați (număr mediu)", "2.889"] in found
    assert ["Datorii / capitaluri proprii", "1,20x"] in found


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_message_with_the_table_is_what_telegram_reads(lang):
    """Only tags of rich messages, each closed, and every row as wide as the table."""
    text = raw(make(financials(LARGE), name=HOSTILE, lang=lang), "finances", lang)
    assert isinstance(text, messages.Rich)
    opened = []
    for closing, tag in re.findall(r"<(/?)([a-z]+)[^>]*>", text):
        assert tag in {"p", "br", "b", "i", "a", "code", "table", "tr", "th", "td"}
        if closing:
            assert opened.pop() == tag
        elif tag != "br":
            opened.append(tag)
    assert not opened
    for line in re.findall(r"<tr>(.*?)</tr>", text):
        cells = re.findall(r"<t[dh]([^>]*)>", line)
        assert sum(int((re.findall(r'colspan="(\d+)"', cell) or [1])[0]) for cell in cells) == 4
    # The newest year stands out.
    assert re.search(r"<td align=\"right\">[^<]+</td><td align=\"right\"><b>[^<]+</b></td></tr>", text)
    said = shown(text)
    assert TEXTS[lang]["tax.note"] in said and TEXTS[lang]["report.disclaimer"] in said and "source.example" in said


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ((8_020, 12_100), ("8,020", "12,100")),
        ((99_999, -5), ("99,999", f"{MINUS}5")),
        ((400, 370_653_210), ("400", "370,653,210")),
        ((-1_200_000_000, 950_000_001), (f"{MINUS}1,200,000,000", "950,000,001")),
        ((0, 370_653_210), ("0", "370,653,210")),
        # A year without a value.
        ((5_000, None, 7_000), ("5,000", "–", "7,000")),
        ((5_000, 6_000, None), ("5,000", "6,000", "–")),
        # Nothing to say.
        ((0, 0, None), None),
        ((None, None), None),
    ],
)
def test_a_row_has_whole_amounts(values, expected):
    assert row("total_equity", *values) == expected


@pytest.mark.parametrize(
    ("years", "expected"),
    [
        (({"net_profit": 9, "net_loss": 0}, {"net_profit": 0, "net_loss": 5}), ("9", f"{MINUS}5")),
        (({"net_loss": 9}, {"net_profit": 5}), (f"{MINUS}9", "5")),
        (({"net_profit": 9, "net_loss": 0}, {"net_profit": 0, "net_loss": 0}), ("9", "0")),
        # Without a loss of zero, a profit of zero does not say what happened.
        (({"net_profit": 9}, {"net_profit": 0}), ("9", "–")),
        (({"net_profit": 0, "net_loss": 0}, {"cash": 5}), ("0", "–")),
        (({"net_profit": 0}, {"net_loss": 0}), None),
    ],
)
def test_profit_and_loss_are_one_row(years, expected):
    assert rows(dict(zip((2024, 2025), years, strict=True))).get("Net result") == expected


@pytest.mark.parametrize(
    ("debt", "equity", "assets", "expected"),
    [
        ((90, 90), (300, -5), (240, 240), (("0.30x", "negative equity"), ("2.67x", "2.67x"))),
        ((90, 90), (0, 300), (240, 240), (("zero equity", "0.30x"), ("2.67x", "2.67x"))),
        # The same words for all years are said once.
        ((90, 90), (-3, -5), (240, 240), (("negative equity",), ("2.67x", "2.67x"))),
        ((0, 90), (300, 300), (240, 240), (("0.00x", "0.30x"), ("no debt", "2.67x"))),
        ((0, 0), (300, 300), (240, 240), (None, ("no debt",))),
        ((90, None), (300, 300), (240, 240), (("0.30x", "–"), ("2.67x", "–"))),
        ((1, 90), (9_000, 300), (240, 240), (("<0.01x", "0.30x"), ("240.00x", "2.67x"))),
        ((90, 90), (None, None), (None, None), (None, None)),
    ],
)
def test_the_ratios_say_in_a_word_why_there_is_none(debt, equity, assets, expected):
    values = zip(("total_debt", "total_equity", "current_assets"), (debt, equity, assets), strict=True)
    years = {2024: {}, 2025: {}}
    for key, pair in values:
        for year, value in zip(years, pair, strict=True):
            years[year] |= {} if value is None else {key: value}
    found = rows(years)
    assert (found.get("Debt / equity"), found.get("Current assets / debt")) == expected
    romanian = rows(years, "ro")
    assert ("capitaluri proprii negative" in str(romanian)) == ("negative equity" in str(expected))
    assert ("capitaluri proprii zero" in str(romanian)) == ("zero equity" in str(expected))
    assert not re.search("fără raport|negative equity|no debt", str(romanian))


def test_no_revenue_and_no_result_are_said():
    zeros = dict.fromkeys(YEAR, 0)
    found = rows({2023: zeros, 2024: zeros, 2025: zeros})
    assert found == {
        "Revenue": ("0", "0", "0"),
        "Net result": ("0", "0", "0"),
        "Debt / equity": ("zero equity",),
        "Current assets / debt": ("no debt",),
    }
    assert rows({2025: zeros}, "ro")["Cifra de afaceri"] == ("0",)
    assert rows({2024: {"net_revenue": 0}, 2025: {"cash": 5}})["Revenue"] == ("0", "–")
    # What is not known is not said to be zero.
    assert not {"Revenue", "Net result"} & set(rows({2025: {"cash": 5}}))


def test_groups_and_details_without_figures_are_left_out():
    text = read(make(financials({2025: {"cash": 500, "total_income": 0}})), "finances")
    assert "Results" not in text and "financed" not in text and "Employees" not in text and "Revenue" not in text
    # A detail is only marked as one under what it is a part of.
    assert table({2025: {"cash": 500}}) == [["Amounts in lei", "2025"], ["What it owns"], ["Cash and bank", "500"]]


@pytest.mark.parametrize(("lang", "said"), [("en", "All the figures are zero."), ("ro", "Toate cifrele sunt zero.")])
def test_nothing_but_zeros_and_neither_revenue_nor_result(lang, said):
    zeros = {"total_equity": 0, "cash": 0}
    text = read(make(financials({2024: zeros, 2025: zeros})), "finances", lang)
    assert f"\n{said}\n🏛" in text


def test_a_year_that_was_not_checked_is_said_and_not_shown():
    text = raw(make(partly({2023: YEAR, 2025: YEAR})), "finances")
    assert "<br>⚠️ The balance sheet for 2024 could not be checked.</p>\n<table" in text and "–" not in text
    found = table({2023: YEAR, 2025: YEAR})
    assert found[0] == ["Amounts in lei", "2023", "2025"] and ["Revenue", "1,000,000", "1,000,000"] in found


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize("balance", [None, failed("anaf_financials"), financials({})])
def test_tax_debts_are_never_said_to_be_absent(lang, balance):
    text = raw(make(balance), "finances", lang)
    assert '<a href="https://www.anaf.ro/restante/">' in text and TEXTS[lang]["tax.note"] in text


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize("balance", [None, failed("anaf_financials")])
def test_the_register_of_pledges_must_be_searched_by_hand(lang, balance):
    text = raw(make(balance), "finances", lang)

    assert '<a href="https://mj.rnpm.ro/">mj.rnpm.ro</a>' in text
    assert TEXTS[lang]["details.pledges"] in text and TEXTS[lang]["pledges.note"] in text
    assert text.index("anaf.ro/restante") < text.index("mj.rnpm.ro")


def test_balance_sheets_that_failed_or_do_not_exist():
    for balance, said in ((failed("anaf_financials"), "could not be checked"), (financials({}), "no data found")):
        text = raw(make(balance), "finances")
        assert f"ANAF balance sheets: {said}\n\n🏛" in text


def test_a_source_is_given_once_with_a_link_for_each_year():
    result = financials({2024: YEAR, 2025: YEAR})
    facts = [f.model_copy(update={"source_url": f"https://source.example/{f.as_of.year}"}) for f in result.facts]
    report = make(result.model_copy(update={"facts": facts}))

    for section in ("finances", "sources"):
        (line,) = [line for line in raw(report, section).splitlines() if "source.example/2025" in line]
        assert line.removeprefix("<p>").removesuffix("</p>") == (
            '🔗 source.example: <a href="https://source.example/2024">2024</a> · '
            '<a href="https://source.example/2025">2025</a> · retrieved 23 December 2026'
        )


# --- Court cases and who is suing ---


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_court_section(lang):
    text = read(make(cases=detailed_courts()), "courts", lang)
    expected = {
        "en": (
            "⚖️ Court cases\n",
            "Cases found: 7\nSearched from: 23 December 2023\n",
            "Started by the company: 1\nBrought against the company: 3\nInsolvency cases of the company itself: 1\n",
            "By category\nLitigii cu profesioniştii: 4\nCivil: 3\n",
            "Matched by name.",
        ),
        "ro": (
            "⚖️ Dosare în instanță\n",
            "Dosare găsite: 7\nCăutare începând cu: 23.12.2023\n",
            "Pornite de companie: 1\nPornite împotriva companiei: 3\nDosare de insolvență ale companiei: 1\n",
            "Pe categorii\nLitigii cu profesioniştii: 4\nCivil: 3\n",
            "Identificate după nume.",
        ),
    }
    for part in expected[lang]:
        assert part in text
    assert TEXTS[lang]["details.overview_note"] in text and TEXTS[lang]["chat.partial"] not in text


def test_groups_without_cases_are_left_out_but_not_those_people_look_for():
    text = read(make(), "courts")
    assert "Cases found: 0" in text and "Brought against the company: 0" in text
    assert "Criminal cases" not in text and "By category" not in text


def test_many_categories_are_cut_and_the_pdf_has_them():
    categories = [CategoryCount(f"Categoria {n}", 1) for n in range(12)] + [CategoryCount("", 1)]
    text = read(make(cases=detailed_courts(categories=categories)), "courts")
    assert "Categoria 9: 1\nThe rest is in the PDF.\n" in text and "Categoria 10" not in text
    assert "without a category: 2" in read(make(cases=detailed_courts(categories=[CategoryCount("", 2)])), "courts")


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_who_is_suing_and_the_creditors(lang):
    text = raw(make(cases=detailed_courts()), "suing", lang)
    for name in (SUING, SUING_PERSON, CREDITOR):
        assert f"<b>{name}</b>\n" in text
    assert f"\n\n1. <b>{SUING}</b>\n" in text and f"\n\n2. <b>{SUING_PERSON}</b>\n" in text
    # The only one of its list has no number.
    assert f"\n\n<b>{CREDITOR}</b>\n" in text
    assert text.index(SUING_PERSON) < text.index(TEXTS[lang]["details.creditors"]) < text.index(CREDITOR)
    for key in ("chat.no_proof", "chat.same_name", "details.appeal_note", "details.creditors_note"):
        assert text.count(TEXTS[lang][key]) == 1, key
    assert ("latest filed on 3 February 2026" if lang == "en" else "cel mai nou din 03.02.2026") in shown(text)
    assert TEXTS[lang]["report.matched_by_name"] in text
    assert TEXTS[lang]["chat.partial"] not in text


def test_no_creditors_without_an_own_insolvency():
    text = read(make(), "suing")
    assert "\n\nNobody.\n\n" in text and "Creditors" not in text and "listed by the court" not in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_nobody_is_suing(lang):
    said = {"en": ("Nobody", "in what could be checked"), "ro": ("Nimeni", "în ce s-a putut verifica")}[lang]
    owed = detailed_courts(suing=[], against=0)
    for cases, besides in ((courts(), False), (owed, True)):
        for partial in (False, True):
            text = read(make(cases=cases.model_copy(update={"partial": partial})), "suing", lang)
            (line,) = [line for line in text.splitlines() if line.startswith(said[0])]
            assert (said[1] in line) == partial
            assert (("insolvency" in line) or ("insolvența" in line)) == besides


def parties(count: int, name="PARTEA {n:03} SRL") -> list[CourtParty]:
    return [CourtParty(name.format(n=n), 200 - n, date(2026, 1, 1)) for n in range(count)]


@pytest.mark.parametrize("kind", ["suing", "creditors"])
@pytest.mark.parametrize(
    ("count", "more", "said"),
    [
        (10, 0, None),
        (11, 0, "not listed here: 1\nThe PDF has all of them."),
        (100, 7, "not listed here: 97\nThe PDF has the first 100."),
    ],
)
def test_the_first_ten_and_what_the_pdf_has(kind, count, more, said):
    text = read(make(cases=detailed_courts(**{kind: parties(count), f"{kind}_more": more})), "suing")
    assert "PARTEA 009" in text and "PARTEA 010" not in text
    assert said in text if said else "PDF" not in text


def test_very_long_names_leave_room_for_fewer():
    long = parties(100, "{n:03}" + "😀" * 117)
    text = raw(make(cases=detailed_courts(suing=long, creditors=long), name="Ș" * 9000), "suing")
    assert "\n\n1. <b>000" in text and "<b>009" not in text and text.count("The PDF has all of them.") == 2


def test_what_cannot_be_known_of_the_parties_is_said():
    missing = detailed_courts(suing=[], suing_unnamed=4, suing_left_out=2, creditors=[], creditors_unnamed=1)
    text = read(make(cases=missing), "suing")
    for said in (
        TEXTS["en"]["parties.unknown"],
        TEXTS["en"]["suing.unnamed"].format(count=4),
        TEXTS["en"]["parties.left_out"].format(count=2),
        TEXTS["en"]["creditors.unnamed"].format(count=1),
    ):
        assert said in text


@pytest.mark.parametrize("section", ["courts", "suing"])
def test_courts_that_were_checked_in_part_not_at_all_or_long_ago(section):
    partial = detailed_courts().model_copy(update={"partial": True})
    assert "⚠️ Checked only in part: there may be more." in read(make(cases=partial), section)
    assert "Court cases: could not be checked" in read(make(cases=failed("courts")), section)
    old = courts().model_copy(update={"overview": None})
    assert TEXTS["en"]["details.not_in_report.many"] in read(make(cases=old), section)


# --- Representatives and sources ---


def test_the_representatives():
    text = raw(make(), "people")
    assert f"1. <b>{PERSON}</b>\nadministrator\n\n" in text
    assert "2. <b>PERSOANA DOI</b>\njudicial liquidator\n" in text
    # Once, with the link.
    assert text.count("data of 3 December 2026") == 1


def test_representatives_that_may_not_be_all_and_those_without_a_page():
    partial = represented("partial")
    assert TEXTS["en"]["people.partial"] in read(make(people=partial), "people")
    text = read(make(people=represented(), registered=failed("registry")), "people")
    assert "From the trade registry file, data of 3 December 2026." in text


def test_representatives_of_a_registry_that_failed_altogether():
    report = make(registered=failed("registry"))
    results = [result.model_copy(update={"representatives": None}) for result in report.results]
    text = read(report.model_copy(update={"results": results}), "people")
    assert "Could not be checked." in text and TEXTS["en"]["details.not_in_report.people"] not in text


@pytest.mark.parametrize("section", ["people", "sources"])
def test_the_registry_file_is_dated_even_on_the_day_it_was_imported(section):
    registered = registry((1048, "funcțiune"))
    facts = [f.model_copy(update={"as_of": TODAY}) for f in registered.facts]
    text = read(make(registered=registered.model_copy(update={"facts": facts})), section)
    assert text.count("retrieved 23 December 2026 · data of 23 December 2026") == 1


def test_romanian_words_agree_with_their_source():
    everything = make(failed("anaf_financials"), failed("courts"), registered=failed("registry"))
    text = read(everything, "sources", "ro")
    assert "Starea companiei la ANAF: verificată\n" in text
    assert text.count(": nu s-au putut verifica") == 3 and "s-a putut" not in text
    text = read(make(partly({2025: YEAR}), courts(partial=True)), "sources", "ro")
    assert text.count(": verificate doar parțial") == 2 and "comerțului: verificate\n" in text
    assert "Dosarele din instanțe: nu s-au putut verifica" in read(make(cases=failed("courts")), "courts", "ro")


# --- Which sections have a button ---


def offered(section="brief", **values) -> list[str]:
    rows = views.keyboard(make(**values), "en", watched=False, opened=section).inline_keyboard
    # Never a row that is longer, and never one in the middle that is shorter.
    assert all(len(row) == 2 for row in rows[:-3]) and len(rows[-3]) in (1, 2)
    assert [messages.parse_callback(b.callback_data).action for b in rows[-2]] == ["compare"]
    return [messages.parse_callback(b.callback_data).section for row in rows[:-2] for b in row]


NONE = represented(people=[])


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"cases": detailed_courts()}, ["risk", "finances", "tax", "courts", "suing", "people", "sources"]),
        # Nothing found.
        ({}, ["risk", "finances", "tax", "people", "sources"]),
        ({"people": NONE}, ["risk", "finances", "tax", "sources"]),
        ({"balance": financials({}), "people": NONE}, ["risk", "finances", "tax", "sources"]),
        # Cases, but nobody who sues.
        (
            {"cases": detailed_courts(suing=[], creditors=[])},
            ["risk", "finances", "tax", "courts", "people", "sources"],
        ),
        # Somebody who is not named.
        *(
            (
                {"cases": detailed_courts(**{"suing": [], "creditors": []} | missing)},
                ["risk", "finances", "tax", "courts", "suing", "people", "sources"],
            )
            for missing in (
                {"suing_unnamed": 1},
                {"suing_left_out": 1},
                {"creditors_unnamed": 1},
                {"creditors_left_out": 1},
                {"creditors": None},
            )
        ),
        # What was not checked is explained in the section.
        ({"cases": failed("courts")}, ["risk", "finances", "tax", "courts", "suing", "people", "sources"]),
        ({"cases": courts(partial=True)}, ["risk", "finances", "tax", "courts", "suing", "people", "sources"]),
        (
            {"cases": courts().model_copy(update={"overview": None})},
            ["risk", "finances", "tax", "courts", "suing", "people", "sources"],
        ),
        *(
            ({"people": represented(status, people=[])}, ["risk", "finances", "tax", "people", "sources"])
            for status in ("partial", "unavailable", "failed", "not_imported")
        ),
        ({"people": NONE, "registered": failed("registry")}, ["risk", "finances", "tax", "people", "sources"]),
        *(
            (values, ["risk", "finances", "tax", "contracts", "people", "sources"])
            for values in (
                {"seap": won()},
                {"ted": tenders(contracts=1, newest=[eu_award()])},
                # Not checked, or not in full.
                {"seap": failed("contracts")},
                {"ted": failed("tenders")},
                {"seap": contracts(("2026-Q3",))},
                {"ted": tenders(partial=True, more=True)},
                {"funds": eu_funds(project())},
                {"funds": failed("eu_funds")},
                {"funds": eu_funds(missing=["POR"])},
                {"funds": eu_funds(unclear=2)},
                {"funds": eu_funds(unlisted=True)},
            )
        ),
    ],
)
def test_there_is_a_button_for_each_section_with_something_in_it(values, expected):
    assert offered(**values) == expected


def test_an_old_button_opens_a_section_that_has_none_now():
    """It is then there, marked as open, until it is closed."""
    values = {"people": NONE}
    assert offered("suing", **values) == ["risk", "finances", "tax", "brief", "sources", "brief"]
    assert "Nobody." in read(make(**values), "suing")
    assert offered("people", **values) == ["risk", "finances", "tax", "brief", "sources", "brief"]
    assert TEXTS["en"]["people.none"] in read(make(**values), "people")
    assert "Cases found: 0" in read(make(**values), "courts")


@pytest.mark.parametrize("status", ["unavailable", "failed", "not_imported"])
def test_representatives_that_are_not_known(status):
    text = read(make(people=represented(status, people=[], file_date=None)), "people")
    assert TEXTS["en"][f"people.{status}"] in text and TEXTS["en"]["people.none"] not in text


def test_the_sources():
    assert "Matched by name" not in raw(make(cases=failed("courts")), "sources")
    text = raw(make(failed("anaf_financials"), courts(partial=True)), "sources")
    for line in (
        "<b>ANAF company status:</b> checked",
        "⚠️ <b>ANAF balance sheets:</b> could not be checked",
        "⚠️ <b>Court cases:</b> checked only in part",
        "<b>Trade registry statuses:</b> checked",
        "<b>VAT number in VIES:</b> checked",
    ):
        assert f"\n{line}\n" in text
    assert "Matched by name." in text
    page = '<a href="https://source.example/page">source.example</a>'
    # The date of the data only where it is another one.
    assert text.count(f"🔗 {page} · retrieved 23 December 2026\n") == 6
    assert f"🔗 {page} · retrieved 23 December 2026 · data of 3 December 2026" in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_old_registry_data_is_said_with_its_date(lang):
    old, newer = (make(registered=registry_of(day), lang=lang) for day in (OLD, NOT_OLD))
    for section in ("brief", "sources"):
        assert f"\n⚠️ {OLD_NOTE[lang]}\n" in raw(old, section, lang)
        assert "60" not in raw(newer, section, lang)
    # Everything was checked.
    assert TEXTS[lang]["report.no_flags"] in raw(old, "brief", lang)
    assert TEXTS[lang]["report.no_flags.gaps"] not in raw(old, "brief", lang)
    assert TEXTS[lang]["status.many.ok"] in raw(old, "sources", lang).split(TEXTS[lang]["source.registry"][1:])[1]


def test_a_page_with_data_of_several_dates_names_none_of_them():
    report = make()
    assert "31 December" not in read(report, "finances") and "31 December" not in read(report, "sources")


def test_a_page_is_given_once_though_each_fact_has_its_own_time():
    result = company()
    facts = [
        f.model_copy(update={"retrieved_at": datetime(2026, 12, 23, 10, 0, 0, n, tzinfo=UTC)})
        for n, f in enumerate(result.facts)
    ]
    report = make()
    results = [result.model_copy(update={"facts": facts}), *report.results[1:]]
    assert raw(report.model_copy(update={"results": results}), "sources").count("<a href=") == 9


# --- The tax status ---

TAXES = {
    "vat_since": "1994-07-01",
    "vat_cash": False,
    "vat_split": True,
    "e_invoice": True,
    "reactivated_on": "2021-05-06",
}


def test_the_tax_status_in_romanian():
    text = read(make(tax=company(**TAXES), lang="ro"), "tax", "ro")

    assert (
        "🏛 Situație fiscală\n"
        "Starea înregistrării: INREGISTRAT din data 23.10.1997\n"
        "Plătitor de TVA: da\n"
        "Plătitor de TVA din: 01.07.1994\n"
        "TVA la încasare: nu\n"
        "Plata defalcată a TVA (split TVA): da\n"
        "Înscrisă în Registrul RO e-Factura: da\n"
        "Inactivă la ANAF: nu\n"
        "Reactivată la: 06.05.2021\n"
        "Cod de TVA valabil pentru comerțul în UE (VIES): da\n"
        "Nicio organizație cu acest nume pe lista de sancțiuni a UE din 08.12.2026.\n"
        "\n"
        "Proprietarii și administratorii companiei nu sunt căutați în lista de sancțiuni.\n"
        "Lista este din 08.12.2026 și a fost comparată ultima dată cu cea oficială la 23.12.2026.\n"
        "\n"
        "🔗 source.example · preluat la 23.12.2026\n"
    ) in text


def test_an_inactive_company_has_its_dates():
    dates = {"inactive_since": "2020-01-02", "deregistered_on": "2021-03-04"}
    text = read(make(tax=company(inactive=True, vat_payer=None, **dates)), "tax")

    assert "Inactive at ANAF: yes\nInactive since: 2 January 2020\nDeregistered on: 4 March 2021\n" in text
    # What ANAF did not say is left out.
    assert "VAT payer" not in text and "e-Factura" not in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_what_vies_says(lang):
    texts = TEXTS[lang]
    valid, invalid, busy = (read(make(vat=vat, lang=lang), "tax", lang) for vat in (None, vies(False), failed("vies")))

    assert f"{texts['fact.valid']}: {texts['yes']}" in valid and texts["vies.invalid"] not in valid
    assert f"{texts['fact.valid']}: {texts['no']}" in invalid and texts["vies.invalid"] in invalid
    assert texts["status.one.failed"] in busy
    assert texts["fact.valid"] not in busy and texts["vies.invalid"] not in busy


def test_the_sources_say_that_a_vat_number_is_not_valid():
    """Its line only says that VIES was checked."""
    for lang, said in (("en", "The VAT number is not valid in VIES."), ("ro", "Codul de TVA nu este valabil în VIES.")):
        assert said in read(make(vat=vies(False), lang=lang), "sources", lang)
        assert said not in read(make(lang=lang), "sources", lang)


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_a_busy_vies_is_named_in_the_report(lang):
    texts = TEXTS[lang]
    text = read(make(vat=failed("vies"), lang=lang), "brief", lang)

    assert texts["gaps.failed"].format(sources=texts["source.vies"]) in text
    assert "✅" not in text and texts["report.no_flags.gaps"] in text


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize("section", ["brief", *messages.SECTIONS])
def test_a_report_from_before_a_source_opens_in_every_section(section, lang):
    report = make(lang=lang)
    old = Report.model_validate_json(report.model_copy(update={"results": report.results[:4]}).model_dump_json())

    text = read(old, section, lang)

    # Neither an error nor an answer.
    one, many = (TEXTS[lang][f"details.not_in_report.{number}"] for number in ("one", "many"))
    lacking = {"tax": {one}, "contracts": {many}, "sources": {one, many}}.get(section, set())
    assert {said for said in (one, many) if said in text} == lacking
    assert TEXTS[lang]["fact.valid"] not in text and TEXTS[lang]["report.no_flags"] not in text.split("\n")
    # Of those it lacks, only the sanctions list can raise a flag.
    missing = TEXTS[lang]["gaps.missing"].format(sources=TEXTS[lang]["source.sanctions"])
    assert text.count("⚠️") == (2 if section == "brief" else 0) and (f"\n⚠️ {missing}\n" in text) == (section == "brief")
    assert views.keyboard(old, lang, watched=False, opened=section)


# --- The EU sanctions list ---


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_a_name_that_is_not_on_the_sanctions_list(lang):
    """It is never said that the company is not sanctioned."""
    texts, day = TEXTS[lang], "08.12.2026" if lang == "ro" else "8 December 2026"
    report = make(lang=lang)

    for section in ("tax", "sources"):
        text = read(report, section, lang)
        assert texts["sanctions.none"].format(date=day) in text and texts["sanctions.people"] in text
        assert texts["sanctions.unsure"] not in text and texts["sanctions.old"].format(days=7) not in text
        # In Romania it is already the next day.
        checked = "23.12.2026" if lang == "ro" else "23 December 2026"
        assert texts["sanctions.checked"].format(date=day, checked=checked) in text
    assert "sanc" not in read(report, "brief", lang).lower()


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_a_name_that_is_on_the_sanctions_list_may_be_another_companys(lang):
    texts, day = TEXTS[lang], "08.12.2026" if lang == "ro" else "8 December 2026"
    one, many = make(listed=sanctions(1), lang=lang), make(listed=sanctions(5), lang=lang)

    brief = read(one, "brief", lang)
    assert f"🟠 {texts['flag.sanctions_name_match.title']}\n" in brief
    assert texts["summary.sanctions_name_match"] in brief
    for text in (texts["flag.sanctions_name_match.title"], texts["summary.sanctions_name_match"]):
        assert ("another company" if lang == "en" else "altă companie") in text
    for section in ("tax", "sources"):
        assert texts["sanctions.one"].format(date=day) in read(one, section, lang)
        assert texts["sanctions.many"].format(date=day, count=5) in read(many, section, lang)
        assert texts["sanctions.unsure"] in read(one, section, lang)
    assert f"\n{texts['fact.reference']}: EU.1.99\n\n" in read(one, "tax", lang)
    listed = f"\n{texts['fact.reference']}: EU.1.99, EU.2.99, EU.3.99\n{texts['awards.more'].format(count=2)}\n"
    assert listed in read(many, "tax", lang)


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_a_sanctions_list_that_is_old_or_was_not_checked(lang):
    texts, day = TEXTS[lang], "08.12.2026" if lang == "ro" else "8 December 2026"
    old, lost = make(listed=sanctions(partial=True), lang=lang), make(listed=failed("sanctions"), lang=lang)

    for section in ("tax", "sources"):
        said = read(old, section, lang)
        checked = "13.12.2026" if lang == "ro" else "13 December 2026"
        assert texts["sanctions.checked"].format(date=day, checked=checked) in said
        assert texts["sanctions.old"].format(days=7) in said and texts["status.one.partial"] in said
        said = read(lost, section, lang)
        assert texts["status.one.failed"] in said and texts["sanctions.none"][:15] not in said
        assert texts["sanctions.people"] not in said and texts["sanctions.checked"][:12] not in said
    for report, gap in ((old, "gaps.partial"), (lost, "gaps.failed")):
        brief = read(report, "brief", lang)
        assert texts["report.no_flags.gaps"] in brief and "✅" not in brief
        assert f"⚠️ {texts[gap].format(sources=texts['source.sanctions'])}\n" in brief


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_no_flags_claims_nothing_of_a_source_that_the_report_lacks(lang):
    """A report from before the sanctions list, which can raise a flag. The other sources that came later cannot."""
    texts, report = TEXTS[lang], make(lang=lang)

    def without(source: str) -> str:
        results = [result for result in report.results if result.source != source]
        return read(
            Report.model_validate_json(report.model_copy(update={"results": results}).model_dump_json()), "brief", lang
        )

    assert (
        f"⚠️ {texts['report.flags']}: {texts['report.no_flags.gaps']}\n"
        f"⚠️ {texts['gaps.missing'].format(sources=texts['source.sanctions'])}\n"
    ) in without("sanctions")
    # Its stored summary said that nothing was found.
    assert texts["summary.no_flags"] in [sentence.text for sentence in report.sentences]
    assert texts["summary.no_flags"] not in without("sanctions")
    assert f"• {texts['summary.no_flags.gaps']}\n" in without("sanctions")
    for source in ("vies", "contracts", "tenders", "eu_funds"):
        assert f"✅ {texts['report.flags']}: {texts['report.no_flags']}\n" in without(source)
        assert f"• {texts['summary.no_flags']}\n" in without(source)


# --- Public contracts ---


def test_the_contracts_in_romanian():
    ted = tenders(contracts=2, newest=[eu_award(7), eu_award(6, buyer="", signed=date(2025, 1, 2))])
    text = read(make(seap=won(), ted=ted, lang="ro"), "contracts", "ro")

    assert (
        "\n\n🏗 Contracte publice\n"
        "Trimestre acoperite: din trim. IV 2024 până în trim. III 2026\n"
        "Contracte găsite: 14\n"
        "Fără acord-cadru: 5\n"
        "Acorduri-cadru: 2\n"
        "În baza unui acord-cadru: 7\n"
        "Cumpărători diferiți: 4\n"
        "\nCele mai noi întâi:\n\n"
        "1. COMUNA EXEMPLU\n03.02.2026 · fără valoare publicată · în baza unui acord-cadru\n\n"
        "2. COMUNA EXEMPLU\n09.01.2026 · 1.234.567 lei · acord-cadru\n\n"
        "3. COMUNA EXEMPLU\n03.02.2026 · 5 lei\n\n"
        "Altele, care nu apar aici: 11\n"
        "\n"
        "Valorile sunt cele publicate, pentru întregul contract, chiar dacă îl împart mai multe companii, "
        "deci nu se pot aduna."
    ) in text
    assert (
        "\n\n🇪🇺 Licitații europene\n"
        "Anunțuri de atribuire cu compania printre câștigători: 2\n"
        "\nCele mai noi întâi:\n\n"
        "1. COMUNA EXEMPLU\nanunțul 7-2026 din 03.02.2026\n\n"
        "2. cumpărător nemenționat\nanunțul 6-2026 din 02.01.2025\n"
        "\n"
        "TED este jurnalul UE"
    ) in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_a_notice_links_to_its_page_in_the_language_of_the_report(lang):
    text = raw(make(ted=tenders(contracts=1, newest=[eu_award(7)]), lang=lang), "contracts", lang)
    assert f'<a href="https://ted.europa.eu/{lang}/notice/-/detail/7-2026">' in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_what_the_contracts_section_says_of_its_limits(lang):
    texts, ted = TEXTS[lang], tenders(contracts=1, newest=[eu_award()])
    some, none = (read(make(**found, lang=lang), "contracts", lang) for found in ({"seap": won(), "ted": ted}, {}))
    for source in ("contracts", "tenders"):
        # The first is about what is listed, the second also about what "none" means.
        assert texts[f"{source}.values_note"] in some and texts[f"{source}.values_note"] not in none
        assert texts[f"{source}.match_note"] in some and texts[f"{source}.match_note"] in none
    assert texts["tenders.overlap_note"] in some


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_no_contracts_are_only_none_in_the_quarters_covered(lang):
    texts = TEXTS[lang]
    text = read(make(lang=lang), "contracts", lang)
    assert texts["contracts.none"] in text and texts["tenders.none"] in text and "⚠️" not in text

    partly = make(seap=contracts(("2025-Q1", "2026-Q3")), ted=tenders(partial=True, more=True), lang=lang)
    text = read(partly, "contracts", lang)
    quarters = "Q1 2025, Q3 2026" if lang == "en" else "trim. I 2025, trim. III 2026"
    assert f"⚠️ {texts['contracts.missing'].format(quarters=quarters)}\n{texts['contracts.none.gaps']}\n" in text
    assert f"⚠️ {texts['chat.partial']}\n{texts['tenders.none.gaps']}\n" in text
    assert texts["contracts.none"] not in text and texts["tenders.none"] not in text
    brief = read(partly, "brief", lang)
    named = f"{texts['source.contracts']}, {texts['source.tenders']}"
    assert texts["gaps.partial"].format(sources=named) in brief and "✅" not in brief


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize("lost", ["contracts", "tenders"])
def test_one_of_the_two_sources_failing_leaves_the_other(lost, lang):
    texts = TEXTS[lang]
    ted = tenders(contracts=1, newest=[eu_award(7)])
    found = {"seap": won(), "ted": ted} | {"seap" if lost == "contracts" else "ted": failed(lost)}
    text = read(make(**found, lang=lang), "contracts", lang)

    name = f"{texts[f'source.{lost}'][0].upper()}{texts[f'source.{lost}'][1:]}"
    assert f"{name}: {texts['status.many.failed']}\n" in text
    assert (texts["contracts.total"].format(count=14) in text) == (lost == "tenders")
    assert ("7-2026" in text) == (lost == "contracts")
    assert not any(
        texts[f"{source}.none{gaps}"] in text for source in ("contracts", "tenders") for gaps in ("", ".gaps")
    )


def test_a_count_that_is_only_a_minimum_says_so():
    text = read(make(ted=tenders(contracts=240, more=True, newest=[eu_award()] * 10)), "contracts")
    assert "Award notices with the company as a winner: at least 240\n" in text
    assert "More, not listed here: at least 230\n" in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_notices_that_could_not_be_matched_are_told(lang):
    texts = TEXTS[lang]
    unmatched = texts["tenders.unmatched"].format(count=2)
    listed = tenders(contracts=2, more=True, unmatched=2, newest=[eu_award(1), eu_award(2)])
    text = read(make(ted=listed, lang=lang), "contracts", lang)
    # All that are certain are there, so nothing is said to be missing from the list.
    total = texts["tenders.total"].format(count=texts["awards.at_least"].format(count=2))
    assert f"{total}\n⚠️ {unmatched}\n\n{texts['awards.newest']}\n\n1. " in text
    assert texts["awards.more"].partition("{")[0] not in text

    alone = make(ted=tenders(partial=True, more=True, unmatched=2), lang=lang)
    text = read(alone, "contracts", lang)
    assert f"{texts['tenders.none.unmatched']}\n⚠️ {unmatched}\n" in text
    assert texts["tenders.none"] not in text and texts["tenders.none.gaps"] not in text
    assert texts["gaps.partial"].format(sources=texts["source.tenders"]) in read(alone, "brief", lang)


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_sources_name_the_quarters_that_are_missing(lang):
    said = TEXTS[lang]["contracts.missing"].format(quarters="Q1 2025" if lang == "en" else "trim. I 2025")
    assert f"\n⚠️ {said}\n" in read(make(seap=contracts(("2025-Q1",)), lang=lang), "sources", lang)
    missing = TEXTS[lang]["contracts.missing"].partition(":")[0]
    assert missing not in read(make(seap=contracts(), lang=lang), "sources", lang)


def test_the_chat_lists_fewer_contracts_when_they_do_not_fit():
    long = "INSTITUȚIA EXEMPLU " * 8
    seap = won(contracts=300, newest=[award(buyer=long)] * 10)
    ted = tenders(contracts=10, newest=[eu_award(n, buyer=long) for n in range(10)])
    text = read(make(seap=seap, ted=ted), "contracts")

    assert len(re.findall(r"\n\n\d+\. INSTITUȚIA", text)) == 10
    assert "More, not listed here: 304\nThe PDF has the newest 10.\n" in text
    assert "More, not listed here: 5\nThe PDF has all of them.\n" in text


@pytest.mark.parametrize("section", ["brief", *messages.SECTIONS])
def test_values_of_contracts_are_never_added_up(section):
    values = (1_000_003, 2_000_005, 4_000_009)
    text = read(make(seap=won(newest=[award(value=value) for value in values])), section)

    assert text.count("lei") >= 3 or section != "contracts"
    sums = {values[0] + values[1], values[0] + values[2], values[1] + values[2], sum(values)}
    assert not any(f"{total:,}" in text for total in sums)
    if section != "contracts":
        assert not any(f"{value:,}" in text for value in values)


@pytest.mark.parametrize(
    ("seap", "line"),
    [
        (won(), "🏗 Public contracts: 14 (published since Q4 2024, framework agreements: 2)\n"),
        (won(frameworks=0), "🏗 Public contracts: 12 (published since Q4 2024)\n"),
        (
            won(frameworks=0, missing=("2026-Q3",)),
            "(published since Q4 2024)\nChecked only in part: there may be more.",
        ),
        (contracts(), None),
        (contracts(("2026-Q3",)), None),
        (failed("contracts"), None),
    ],
)
def test_the_report_has_the_number_of_contracts_if_there_are_any(seap, line):
    text = read(make(seap=seap, ted=tenders(contracts=3, newest=[eu_award()])), "brief")
    assert (line in text) if line else "🏗" not in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_sources_say_which_tenders_are_left_out(lang):
    """The tenders are not partial as long as some are certain, so that the report is reused."""
    texts = TEXTS[lang]
    minimum = f"⚠️ {texts['tenders.total'].format(count=texts['awards.at_least'].format(count=2))}\n"
    unclear = f"⚠️ {texts['tenders.unmatched'].format(count=3)}\n"

    def said(**values) -> tuple[bool, bool]:
        text = read(make(ted=tenders(**values), lang=lang), "sources", lang)
        return minimum in text, unclear in text

    some = {"contracts": 2, "newest": [eu_award(), eu_award(2)]}
    assert said(**some, more=True, unmatched=3) == (True, True)
    assert said(**some, more=True) == (True, False)
    assert said(**some) == (False, False)
    assert said(partial=True, more=True, unmatched=3) == (False, True)
    assert "0" not in read(make(ted=tenders(partial=True, more=True), lang=lang), "sources", lang).split("TED")[1][:60]


# --- EU-funded projects ---


def projects_part(lang="en", **found) -> str:
    """The last part of the section, without the company and the closing line."""
    text = read(make(**found, lang=lang), "contracts", lang)
    return text[text.index("💶") :].rpartition("\n\n")[0]


def test_the_eu_projects_in_romanian():
    funds = eu_funds(
        project(title="Extinderea atelierului"),
        project(title="", programme="POCU", value=None, stage="terminated", started=None),
        total=12,
    )
    assert projects_part("ro", funds=funds) == (
        "💶 Proiecte cu fonduri europene\n"
        "Programe verificate, cu data fiecărei liste, așa cum a fost publicată: "
        "31.08.2025 (POIM, POR, POCU, POC, POAT), "
        "16.09.2024 (POCA, POAD)\n"
        "Proiecte găsite: 12\n"
        "\nCele mai noi întâi:\n\n"
        "1. Extinderea atelierului\n"
        "POR (regional) · finalizat · început la 03.02.2019 · 2.345.678 lei\n\n"
        "2. fără titlu publicat\n"
        "POCU (capital uman) · contract reziliat · fără valoare publicată\n\n"
        "Altele, care nu apar aici: 10\n"
        "\n"
        "Valoarea este a întregului proiect, așa cum a fost publicată, nu suma primită de companie. Sunt acoperite "
        "doar programele europene din 2014-2020, nu și cele din 2021-2027 sau PNRR. Proiectele sunt identificate după "
        "numele exact al companiei și, unde apare, după forma juridică (SRL, SA), doar dacă ea este beneficiarul "
        "principal. Cele pe un nume mai vechi nu sunt găsite.\n"
        "\n"
        "🔗 source.example · preluat la 23.12.2026"
    )


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_no_eu_projects_are_only_none_in_the_programmes_covered(lang):
    texts = TEXTS[lang]
    none, some = projects_part(lang), projects_part(lang, funds=eu_funds(project()))
    assert texts["funds.none"] in none and "⚠️" not in none
    assert texts["funds.match_note"] in none and texts["funds.match_note"] in some
    assert texts["funds.values_note"] not in none and texts["funds.values_note"] in some

    partly = projects_part(lang, funds=eu_funds(missing=["POR", "POAD"], programmes={}))
    assert f"⚠️ {texts['funds.missing'].format(programmes='POR, POAD')}\n{texts['funds.none.gaps']}\n" in partly
    assert texts["funds.none"] not in partly


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize(("why", "value"), [("unclear", 3), ("unlisted", True)])
def test_eu_projects_that_cannot_be_attributed_are_never_none(lang, why, value):
    texts, funds = TEXTS[lang], eu_funds(**{why: value})
    said = f"⚠️ {texts[f'funds.{why}'].format(count=value)}"
    text = projects_part(lang, funds=funds)
    assert said in text
    assert not any(texts[key].partition("{")[0] in text for key in ("funds.none", "funds.none.gaps", "funds.total"))
    report = make(funds=funds, lang=lang)
    assert said in read(report, "sources", lang)
    assert texts["gaps.partial"].format(sources=texts["source.eu_funds"]) in read(report, "brief", lang)


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_unclear_eu_projects_are_told_beside_those_of_the_company(lang):
    texts = TEXTS[lang]
    text = projects_part(lang, funds=eu_funds(project(title="Al companiei"), unclear=2))
    assert f"⚠️ {texts['funds.unclear'].format(count=2)}\n" in text
    assert texts["funds.total"].format(count=1) in text and "Al companiei" in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_sources_have_the_dates_of_the_programmes(lang):
    text = read(make(funds=eu_funds(missing=["POC"]), lang=lang), "sources", lang)
    assert ("31.08.2025 (POIM, POR" if lang == "ro" else "31 August 2025 (POIM, POR") in text
    assert f"⚠️ {TEXTS[lang]['funds.missing'].format(programmes='POC')}" in text


@pytest.mark.parametrize("lost", ["contracts", "tenders", "eu_funds"])
def test_a_source_that_failed_leaves_the_other_parts_of_the_section(lost):
    found = {"seap": won(), "ted": tenders(contracts=1, newest=[eu_award(7)]), "funds": eu_funds(project())}
    name = {"contracts": "seap", "tenders": "ted", "eu_funds": "funds"}[lost]
    text = read(make(**found | {name: failed(lost)}), "contracts")
    there = {"contracts": "Contracts found: 14", "tenders": "7-2026", "eu_funds": "Projects found: 1"}
    assert {source for source, said in there.items() if said in text} == there.keys() - {lost}
    assert "could not be checked" in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_long_names_in_all_three_parts_fit_in_one_message(lang):
    long = "INSTITUȚIA EXEMPLU PENTRU PROIECTE " * 9
    seap = won(contracts=300, newest=[award("call_off", buyer=long)] * 10, missing=["2025-Q1"])
    ted = tenders(contracts=10, unmatched=3, more=True, newest=[eu_award(n, buyer=long) for n in range(10)])
    funds = eu_funds(*[project(title=long)] * 10, total=18, missing=["POC"], unclear=12)
    text = read(make(seap=seap, ted=ted, funds=funds, lang=lang), "contracts", lang)

    # As many of each.
    counts = [len(re.findall(r"\n\n(?:\d+\. )?INSTITUȚIA", part)) for part in re.split("🇪🇺|💶", text)]
    assert len(set(counts)) == 1 and counts[0] >= 1
    assert text.count(TEXTS[lang]["chat.pdf_newest"].format(count=10)) == 3


# --- Every section ---

REPORTS = {
    "full": {
        "cases": detailed_courts(),
        "seap": won(),
        "ted": tenders(contracts=2, newest=[eu_award(), eu_award(2)]),
        "funds": eu_funds(project()),
    },
    "failed": {
        "balance": failed("anaf_financials"),
        "cases": failed("courts"),
        "registered": failed("registry"),
        "people": represented("failed", people=[], file_date=None),
        "vat": failed("vies"),
        "seap": failed("contracts"),
        "ted": failed("tenders"),
        "funds": failed("eu_funds"),
        "listed": failed("sanctions"),
    },
    "matched": {"listed": sanctions(5, partial=True), "vat": vies(False)},
    "empty": {"balance": financials({}), "people": represented(people=[])},
}


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize("section", ["brief", *messages.SECTIONS])
@pytest.mark.parametrize("kind", REPORTS)
def test_every_section_has_the_company_the_date_and_the_disclaimer(kind, section, lang):
    text = raw(make(**REPORTS[kind], lang=lang), section, lang)
    if isinstance(text, messages.Rich):
        # Its paragraphs are what blank lines are in the others.
        assert text.startswith("<p>") and text.endswith("</p>")
        text = text.replace("</p>\n<p>", "\n\n").replace("<br>", "\n")[3:-4]
    assert text.startswith("🏢 <b>EXEMPLU SRL</b>\nCUI <code>14399840</code> · ")
    assert text.endswith(f"{TEXTS[lang]['report.disclaimer']}</i>")
    assert ("23.12.2026" if lang == "ro" else "23 December 2026") in text.splitlines()[-1]
    # Between the company and the end there is something, and no gap is wider than one line.
    assert text.count("\n\n") >= 2 and "\n\n\n" not in text
    for tag in ("b", "i", "code", "a", "blockquote"):
        assert len(re.findall(rf"<{tag}[ >]", text)) == text.count(f"</{tag}>")
    # Telegram allows no other formatting around or inside `code`.
    assert not re.search(r"<code>[^<]*<(?!/code>)", text)
    assert not re.search(r"<(b|i|a)\b[^>]*>[^<]*<code>", text)


@pytest.mark.parametrize("section", ["brief", *messages.SECTIONS])
def test_text_from_a_source_is_escaped_and_links_nothing(section):
    cases = detailed_courts(suing=[CourtParty(HOSTILE, 1, None)], categories=[CategoryCount(HOSTILE, 7)])
    registered = registry((1048, "funcțiune"), (9001, HOSTILE))
    people = represented(people=[Representative(HOSTILE, HOSTILE)])
    tax = company(registration_status=HOSTILE, vat_since=HOSTILE)
    seap = won(newest=[award(buyer=HOSTILE)])
    ted = tenders(contracts=1, newest=[eu_award(buyer=HOSTILE)])
    funds = eu_funds(project(title=HOSTILE, programme=HOSTILE, stage=HOSTILE))
    listed = sanctions(1)
    listed = listed.model_copy(
        update={"facts": [listed.facts[0], listed.facts[1].model_copy(update={"value": HOSTILE})]}
    )
    report = make(
        cases=cases,
        people=people,
        registered=registered,
        tax=tax,
        seap=seap,
        ted=ted,
        funds=funds,
        listed=listed,
        name=HOSTILE,
    )
    text = raw(report, section)

    assert "\x1b" not in text and "\u202e" not in text and '<a href="x">' not in text
    rest = re.sub(r"<code>.*?</code>|<a href=\"https://[^\"]*\">[^<]*</a>", "", text)
    for trigger in (r"@\w", r"#\w", r"\$\w", r"\bwww\.\w", r"evil\.com", r"(?<![<\w\"/:.])/start", r"\d{3} \d{3}"):
        assert not re.search(trigger, rest), trigger
    # Still readable.
    assert "@someone" in shown(text) and "0722 123 456" in shown(text)


@pytest.mark.parametrize("section", ["brief", *messages.SECTIONS])
def test_the_longest_texts_still_make_one_message(section):
    long = "😀" * 3000
    cases = detailed_courts(
        suing=[CourtParty(long, 1, None)] * 100, categories=[CategoryCount(long, 1)] * 30, creditors=[]
    )
    people = represented(people=[Representative(long, long)] * 10)
    tax = company(registration_status=long, vat_since=long, reactivated_on=long)
    seap = won(contracts=700, newest=[award("call_off", buyer=long, value=10**18)] * 10, missing=["2025-Q1"] * 9)
    ted = tenders(partial=True, more=True, contracts=250, unmatched=249, newest=[eu_award(buyer=long)] * 10)
    listed = [project(title=long, value=10**18, programme="POAD", stage="terminating")] * 10
    funds = eu_funds(*listed, total=40, missing=["POIM", "POR", "POCU"])
    on_list = sanctions(5, partial=True)
    on_list = on_list.model_copy(
        update={"facts": [f.model_copy(update={"value": long}) if f.key == "reference" else f for f in on_list.facts]}
    )
    given = {"cases": cases, "people": people, "tax": tax, "seap": seap, "ted": ted, "funds": funds, "listed": on_list}
    for lang in ("ro", "en"):
        report = make(**given, vat=vies(False), name=long, lang=lang)
        assert len(shown(raw(report, section, lang)).encode("utf-16-le")) // 2 <= 4096


def test_the_date_of_retrieval_is_that_in_romania():
    """Late in the evening it is already the next day in Romania."""
    late = datetime(2026, 12, 23, 23, tzinfo=UTC)
    result = SourceResult(
        source="courts",
        status="ok",
        facts=[fact("courts", "case_count", 0, as_of=date(2026, 12, 24)).model_copy(update={"retrieved_at": late})],
    )
    assert "retrieved 24 December 2026\n" in read(make(cases=result), "sources")


# --- Periods of three years ---


def history(older=(), live=(2023, 2024, 2025), missing=(), lang="en", status=None, partial=False, **values) -> Report:
    """A report with the balance sheets of these years, each from its own page, as imported ones and ANAF's are."""

    def facts(years, host):
        return [
            f.model_copy(update={"source_url": f"https://{host}/{f.as_of.year}"})
            for f in financials(dict.fromkeys(years, YEAR)).facts
        ]

    result = financials(dict.fromkeys(live, YEAR), partial=partial).model_copy(
        update={
            "facts": facts(live, "anaf.example"),
            "older": Older(facts=facts(older, "data.example"), since=2008, missing=list(missing)),
        }
    )
    if status:
        result = result.model_copy(update={"status": status})
    return make(result, lang=lang, **values)


def title_and_notes(report: Report, section="finances", lang="en") -> list[str]:
    """The paragraph above the table."""
    text = raw(report, section, lang)
    (found,) = re.findall(r"<p>(📊.*?)</p>", text)
    return shown(found.replace("<br>", "\n")).split("\n")


def years_of(report: Report, section: str) -> list[str]:
    return re.findall(r'<th align="right">(\d+)</th>', raw(report, section))


def period_buttons(report: Report, section: str, lang="en") -> list[tuple[str, str]]:
    first = views.keyboard(report, lang, watched=False, opened=section).inline_keyboard[0]
    found = [b for b in first if b.text.startswith("◀") or b.text.endswith("▶")]
    return [(b.text, messages.parse_callback(b.callback_data).section) for b in found]


FULL = tuple(range(2008, 2023))


def test_each_period_has_its_table_under_its_years():
    report = history(FULL)
    for section, title, years in (
        ("finances", "📊 Finances · 2023–2025", ["2023", "2024", "2025"]),
        ("finances2", "📊 Finances · 2020–2022", ["2020", "2021", "2022"]),
        ("finances6", "📊 Finances · 2008–2010", ["2008", "2009", "2010"]),
    ):
        assert title_and_notes(report, section) == [title]
        assert years_of(report, section) == years


def test_the_buttons_name_their_years():
    report = history(FULL)
    assert period_buttons(report, "finances2") == [("◀ 2017–2019", "finances3"), ("2023–2025 ▶", "finances")]
    keyboard = views.keyboard(report, "en", watched=False, opened="finances2").inline_keyboard
    assert len(keyboard[0]) == 2
    # Finances stays marked as open, and the watch button knows the period.
    assert [b.callback_data for row in keyboard for b in row if b.text == "▾ 📊 Finances"] == [f"open:{CUI}:en:brief"]
    assert keyboard[-1][-1].callback_data.endswith(":finances2")
    # Only under Finances.
    for section in ("brief", "tax"):
        assert period_buttons(report, section) == []


def test_the_first_and_last_period_have_one_button():
    report = history(FULL)
    assert period_buttons(report, "finances") == [("◀ 2020–2022", "finances2")]
    assert period_buttons(report, "finances6") == [("2011–2013 ▶", "finances5")]
    assert period_buttons(history((2022,)), "finances") == [("◀ 2022", "finances2")]
    assert period_buttons(history(), "finances") == []


@pytest.mark.parametrize(
    ("lang", "said"),
    [("en", "No balance sheet found for 2021."), ("ro", "Nu s-a găsit bilanț pentru 2021.")],
)
def test_a_year_without_a_balance_sheet_is_said(lang, said):
    report = history((2019, 2020, 2022), lang=lang)
    assert title_and_notes(report, "finances2", lang)[1:] == [said]
    assert years_of(report, "finances2") == ["2020", "2022"]


def test_a_year_that_is_not_out_yet_is_not_said_to_have_none():
    report = history((2021, 2022), live=(2023, 2024))
    assert title_and_notes(report) == ["📊 Finances · 2022–2024"]
    assert "2025" not in read(report, "finances").split("🏛")[0]


def test_a_year_that_failed_is_not_called_a_year_without_one():
    # An imported year, and one that ANAF was asked for.
    report = history((2019, 2022), missing=(2020,))
    assert title_and_notes(report, "finances2") == [
        "📊 Finances · 2020–2022",
        "⚠️ The balance sheet for 2020 could not be checked.",
        "No balance sheet found for 2021.",
    ]
    report = history((2022,), live=(2024, 2025), partial=True)
    assert title_and_notes(report) == [
        "📊 Finances · 2023–2025",
        "⚠️ The balance sheet for 2023 could not be checked.",
    ]


def test_a_live_year_that_failed_is_noted_on_every_period_that_has_it():
    # The newest figures are of 2023, so 2023 and the years after are all in the newest period.
    report = history(FULL, live=(2023,), partial=True)
    said = "⚠️ At least one of these years could not be checked: 2024, 2025."
    assert said in title_and_notes(report) and said not in title_and_notes(report, "finances2")
    # Here the newest figures are of 2024, and 2023 is older than all of them.
    report = history((), live=(2024, 2025), partial=True)
    assert "⚠️ The balance sheet for 2023 could not be checked." in title_and_notes(report)


@pytest.mark.parametrize(
    ("lang", "said"),
    [("en", "The years 2008–2018 could not be checked."), ("ro", "Anii 2008–2018 nu s-au putut verifica.")],
)
def test_the_years_that_were_never_imported_are_said_in_the_oldest_period(lang, said):
    report = history((2019, 2020, 2021, 2022), missing=range(2008, 2019), lang=lang)
    assert title_and_notes(report, "finances", lang)[1:] == []
    assert title_and_notes(report, "finances3", lang)[1:] == [f"⚠️ {said}"]


def test_years_that_failed_between_or_after_the_periods_are_not_lost():
    report = history((2015,), missing=(2009, 2018, 2019))
    assert title_and_notes(report)[1:] == ["⚠️ The years 2018–2019 could not be checked."]
    assert title_and_notes(report, "finances2")[1:] == [
        "⚠️ The balance sheet for 2009 could not be checked.",
        "No balance sheet found for 2016.",
    ]
    report = history((2018,), live=(), missing=(2021, 2022))
    assert title_and_notes(report)[1:] == ["⚠️ The years 2021–2022 could not be checked."]


def test_older_figures_are_shown_when_the_live_ones_failed():
    report = history((2021, 2022), live=(), status="failed")
    assert title_and_notes(report) == [
        "📊 Finances · 2021–2022",
        "⚠️ The years 2023–2025 could not be checked.",
    ]
    assert years_of(report, "finances") == ["2021", "2022"]


def test_years_that_could_not_be_checked_are_said_when_there_are_no_figures():
    report = history(live=(), missing=range(2008, 2023))
    text = read(report, "finances")
    assert "ANAF balance sheets: no data found\n⚠️ The years 2008–2022 could not be checked." in text


@pytest.mark.parametrize("section", ["finances2", "finances9"])
def test_a_period_that_is_gone_opens_the_newest(section):
    report = history()
    assert raw(report, section) == raw(report, "finances")
    keyboard = views.keyboard(report, "en", watched=False, opened=section)
    assert keyboard == views.keyboard(report, "en", watched=False, opened="finances")


def test_a_report_from_before_the_history_looks_as_before():
    report = make()
    assert title_and_notes(report) == ["📊 Finances"]
    assert raw(report, "finances3") == raw(report, "finances")
    assert period_buttons(report, "finances") == []


def test_each_year_is_linked_to_where_it_is_from():
    report = history((2022, 2023), live=(2024, 2025))
    lines = raw(report, "finances").split("🔗 ", 1)[1].split("</p>")[0].split("<br>")
    assert [shown(line).removeprefix("🔗 ").split(" · retrieved")[0] for line in lines] == [
        "data.example",
        "anaf.example: 2024 · 2025",
    ]
    assert 'href="https://data.example/2023"' in lines[0] and "data.example/2022" not in raw(report, "finances")


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_every_period_fits_a_message(lang):
    large = {key: -(10**15) for key in YEAR}
    older = Older(facts=financials(dict.fromkeys(range(2008, 2023), large)).facts, since=2008, missing=[2009, 2011])
    result = financials(dict.fromkeys(range(2023, 2026), large)).model_copy(update={"older": older})
    report = make(result, name=HOSTILE, lang=lang)
    for section in ("finances", *(f"finances{number}" for number in range(2, 8))):
        text = raw(report, section, lang)
        assert messages.visible_length(text) <= messages.MESSAGE_LIMIT and len(text) <= 32768


def test_two_separate_missing_years_of_a_period_are_each_named():
    report = history((2017, 2021), live=(2025,), missing=(2020, 2022))
    assert years_of(report, "finances2") == ["2021"]
    assert title_and_notes(report, "finances2")[1:] == [
        "⚠️ The balance sheet for 2020 could not be checked.",
        "⚠️ The balance sheet for 2022 could not be checked.",
    ]


@pytest.mark.parametrize(
    ("older", "live", "missing", "section", "said"),
    [
        # Two inside the period of 2020-2022.
        ((2017, 2022), (2025,), (2020, 2021), "finances2", "2020–2021"),
        # Three at once: a period with no other year has no table, so the one with figures next to them names them.
        ((2023,), (), (2020, 2021, 2022), "finances", "2020–2022"),
    ],
)
def test_a_run_of_missing_years_is_named_as_one(older, live, missing, section, said):
    report = history(older, live=live, missing=missing)
    assert title_and_notes(report, section)[1:] == [f"⚠️ The years {said} could not be checked."]


# --- The sources of the older balance sheets ---

IMPORTED = datetime(2026, 11, 5, 10, tzinfo=UTC)


def imported(*years: int, live=(2023, 2024, 2025), status=None, lang="en", **values) -> Report:
    """A report whose older balance sheets are from the files of data.gov.ro, one for each year."""
    facts = [
        f.model_copy(
            update={"source_url": f"https://data.gov.ro/dataset/bilant_{f.as_of.year}", "retrieved_at": IMPORTED}
        )
        for f in financials(dict.fromkeys(years, YEAR)).facts
    ]
    result = financials(dict.fromkeys(live, YEAR)).model_copy(update={"older": Older(facts=facts, since=2008)})
    if status:
        result = result.model_copy(update={"status": status})
    return make(result, lang=lang, **values)


def balance_source(report: Report, lang="en") -> str:
    """What the sources say of the balance sheets."""
    name = TEXTS[lang]["source.anaf_financials"][1:]
    (block,) = [part for part in raw(report, "sources", lang).split("\n\n") if name in part]
    return block


@pytest.mark.parametrize(("lang", "said"), [("en", "retrieved 5 November 2026"), ("ro", "preluat la 05.11.2026")])
def test_the_sources_name_where_the_imported_years_are_from(lang, said):
    block = balance_source(imported(2012, 2022, lang=lang), lang)
    assert block.splitlines()[-1] == f'🔗 <a href="https://data.gov.ro/dataset/bilant_2022">data.gov.ro</a> · {said}'
    assert block.count("data.gov.ro/") == 1 and "source.example" in block
    # One imported year is no different.
    assert balance_source(imported(2012, lang=lang), lang).endswith(f"data.gov.ro</a> · {said}")


def test_the_imported_years_have_their_source_when_anaf_failed():
    block = balance_source(imported(2021, live=(), status="failed"))
    assert "could not be checked" in block and block.endswith("data.gov.ro</a> · retrieved 5 November 2026")


@pytest.mark.parametrize("older", [None, Older(facts=[], since=2008), "anaf"])
def test_the_sources_without_imported_years_are_as_before(older):
    result = financials({2024: YEAR, 2025: YEAR})
    if older == "anaf":
        older = Older(facts=financials({2019: YEAR}).facts, since=2008)
    before = raw(make(result), "sources")
    assert raw(make(result.model_copy(update={"older": older})), "sources") == before


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_sources_with_imported_years_fit_a_message(lang):
    report = imported(*range(2008, 2023), name=HOSTILE, lang=lang, cases=detailed_courts(), seap=won())
    assert messages.visible_length(raw(report, "sources", lang)) <= messages.MESSAGE_LIMIT


# --- Balance sheets only from before the live years ---

ONLY_OLDER = {
    "en": "ANAF balance sheets: none found for 2023–2025, the newest one found is from 2019",
    "ro": "Bilanțurile de la ANAF: niciunul găsit pentru 2023–2025, cel mai nou găsit este din 2019",
}


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_balance_sheets_only_from_older_years_are_not_called_no_data(lang):
    report = history((2015, 2019), live=(), lang=lang)

    brief, sources = read(report, "brief", lang), read(report, "sources", lang)

    name, said = ONLY_OLDER[lang].split(": ")
    assert f"📊 {name}: {said}" in brief
    assert f"{name}: {said}" in sources
    for text in (brief, sources):
        assert TEXTS[lang]["status.many.not_found"] not in text.split(name)[1].split("\n")[0]


def test_no_balance_sheet_at_all_is_still_no_data():
    assert "ANAF balance sheets: no data found" in read(history((), live=()), "brief")


@pytest.mark.parametrize(
    ("lang", "said"),
    [
        ("en", ["The years 2008–2010 could not be checked.", "The balance sheet for 2015 could not be checked."]),
        ("ro", ["Anii 2008–2010 nu s-au putut verifica.", "Bilanțul din 2015 nu s-a putut verifica."]),
    ],
)
def test_the_sources_name_the_older_years_that_could_not_be_checked(lang, said):
    block = balance_source(history((2019,), missing=(2008, 2009, 2010, 2015), lang=lang), lang)
    assert all(f"⚠️ {line}" in block.splitlines() for line in said)


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_sources_with_many_unchecked_years_fit_a_message(lang):
    report = imported(*range(2009, 2023, 2), name=HOSTILE, lang=lang, cases=detailed_courts(), seap=won())
    sheets = report.result("anaf_financials")
    older = sheets.older.model_copy(update={"missing": list(range(2008, 2024, 2))})
    changed = sheets.model_copy(update={"older": older})
    results = [changed if r.source == sheets.source else r for r in report.results]
    report = report.model_copy(update={"results": results})
    assert messages.visible_length(raw(report, "sources", lang)) <= messages.MESSAGE_LIMIT


# --- The report before the courts answer ---


def preliminary(lang="en", **values) -> Report:
    report = make(lang=lang, **values)
    results = [result for result in report.results if result.source != "courts"]
    flags = evaluate(results, TODAY)
    sentences = template_summary(results, flags, lang, pending=["courts"])
    return report.model_copy(update={"results": results, "flags": flags, "sentences": sentences, "pending": ["courts"]})


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_a_pending_source_is_neither_clean_nor_failed_nor_missing(lang):
    texts = TEXTS[lang]

    report = preliminary(lang)
    text = read(report, "brief", lang)

    assert f"⏳ {texts['report.pending.courts']}\n" in text
    assert f"{texts['report.flags']}:" not in text
    assert texts["summary.no_flags"] not in text and texts["summary.no_flags.gaps"] not in text
    # The courts are named only by the line that says they are pending.
    rest = text.replace(texts["report.pending.courts"], "")
    assert texts["source.courts"] not in rest.lower() and texts["key.cases"] not in rest
    assert "✅" not in text and "⚠️" not in text


def test_a_preliminary_report_keeps_the_flags_and_names_the_other_gaps():
    loss = YEAR | {"net_profit": 0, "net_loss": 5}
    report = preliminary(balance=financials({2025: loss}), registered=failed("registry"))

    text = read(report, "brief")

    assert f"{TEXTS['en']['flag.net_loss.title']}\n⏳ Court cases are still being checked\n⚠️" in text
    gap = TEXTS["en"]["gaps.failed"].format(sources=TEXTS["en"]["source.registry"])
    assert gap in text and "courts" not in text.lower().replace("court cases are still", "")
