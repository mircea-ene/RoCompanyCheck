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
    company,
    courts,
    detailed_courts,
    fact,
    financials,
    own_case,
    registry,
    registry_of,
    represented,
)
from fakes import CUI

from company_check import messages, views
from company_check.models import CategoryCount, Company, CourtParty, Report, Representative, SourceResult
from company_check.rules import evaluate
from company_check.summary import template_summary
from company_check.texts import TEXTS

YEAR = HEALTHY_YEAR | MORE_FIGURES
HOSTILE = 'SC <a href="x">@someone</a> www.evil.com #tag /start $USD 0722 123 456 & \x1b\u202eCO SRL'
MINUS = "\u2212"


def failed(source) -> SourceResult:
    return SourceResult(source=source, status="failed", facts=[])


def make(balance=None, cases=None, people=None, registered=None, name="EXEMPLU SRL", lang="en", **values) -> Report:
    registered = registered or registry((1048, "funcțiune"))
    results = [
        company(name=name),
        balance or financials({2024: YEAR, 2025: YEAR}),
        cases or courts(),
        registered.model_copy(update={"representatives": people or represented()}),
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
        f"Cifra de afaceri: 8,71 mld. lei · {MINUS}3%\n"
        "Pierdere netă: 370,7 mil. lei · +94%\n"
        f"Capitaluri proprii: 2,04 mld. lei · {MINUS}15%\n"
        "Datorii totale: 2,51 mld. lei · +8%\n"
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
    assert key_figures({2023: YEAR, 2025: YEAR})[:2] == ["📊 Balance sheet for 2025", "Revenue: 1 m lei"]
    assert key_figures({2025: YEAR}, "ro")[:2] == ["📊 Bilanțul din 2025", "Cifra de afaceri: 1 mil. lei"]
    assert key_figures({2024: YEAR, 2025: YEAR})[:2] == ["📊 2025 compared with 2024", "Revenue: 1 m lei · 0%"]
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
        assert f"⚠️ {said}\n" in read(report, "finances", lang)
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
    assert "scăzut cu peste 30%" in text and f"696 mii lei · {MINUS}30,4%\n" in text


# --- Finances ---


def rows(years: dict[int, dict], lang="en") -> dict[str, str]:
    """The rows of the finances by label."""
    text = read(make(financials(years)), "finances", lang).replace("\u00a0", " ")
    figures = text.split("\n\n🏛")[0].split("\n\n", 1)[1]
    return dict(line.split(": ", 1) for line in figures.splitlines() if ": " in line)


def row(key: str, *values: int | None, lang="en") -> str | None:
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


def test_the_finances_in_english_look_as_agreed():
    text = raw(make(financials(LARGE)), "finances").replace("\u00a0", " ")
    assert (
        "📊 <b>Finances</b>\n"
        "2023 → 2024 → <b>2025</b>\n"
        "\n"
        "<b>Results</b>\n"
        "Revenue: 7.72 → 8.99 → <b>8.71 bn lei</b>\n"
        "Total income: 7.82 → 7.82 → <b>7.82 bn lei</b>\n"
        "Total expenses: 7.68 → 7.68 → <b>7.68 bn lei</b>\n"
        f"Net result: 119.1 → {MINUS}191.5 → <b>{MINUS}370.7 m lei</b>\n"
        "\n"
        "<b>What it owns</b>\n"
        "Fixed assets: 1.9 → 1.9 → <b>1.9 bn lei</b>\n"
        "Current assets: 2 → 2 → <b>2 bn lei</b>\n"
        "• Stock: 1.2 → 1.2 → <b>1.2 bn lei</b>\n"
        "• Receivables: 800 → 800 → <b>800 m lei</b>\n"
        "• Cash and bank: 94 → 94 → <b>94 m lei</b>\n"
        "\n"
        "<b>How it is financed</b>\n"
        "Equity: 1.8 → 1.8 → <b>1.8 bn lei</b>\n"
        "Debt: 2.16 → 2.16 → <b>2.16 bn lei</b>\n"
        "Debt / equity: 1.20x → 1.20x → <b>1.20x</b>\n"
        "Current assets / debt: 0.93x → 0.93x → <b>0.93x</b>\n"
        "\n"
        "Employees (average): 3,231 → 3,231 → <b>2,889</b>\n"
        "\n"
        "The exact amounts are in the PDF.\n"
        "\n"
        "🏛 <b>"
    ) in text


def test_the_finances_of_one_year_in_romanian_have_no_arrows():
    text = raw(make(financials({2025: LARGE[2025]})), "finances", "ro").replace("\u00a0", " ")
    assert "→" not in text
    assert "📊 <b>Finanțe</b>\n<b>2025</b>\n\n<b>Rezultate</b>\nCifra de afaceri: <b>8,71 mld. lei</b>\n" in text
    assert f"Rezultat net: <b>{MINUS}370,7 mil. lei</b>\n\n<b>Ce deține</b>\n" in text
    assert "• Casa și conturi la bănci: <b>94 mil. lei</b>\n\n<b>Cum se finanțează</b>\n" in text
    assert "Datorii / capitaluri proprii: <b>1,20x</b>\n" in text
    assert "Salariați (număr mediu): <b>2.889</b>\n" in text


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        # A small company has its exact amounts.
        ((8_020, 12_100), "8,020 → 12,100 lei"),
        ((99_999, -5), f"99,999 → {MINUS}5 lei"),
        ((8_020, 100_000), "8 → 100 thousand lei"),
        ((8_020, 100_450), "8.0 → 100.5 thousand lei"),
        # One unit for the row, by the largest value whatever its sign.
        ((950_000, 1_200_000), "0.95 → 1.2 m lei"),
        ((-1_200_000_000, 950_000_000), f"{MINUS}1.2 → 0.95 bn lei"),
        ((500_000, 999_960), "0.5 → 1 m lei"),
        # What is small beside the largest does not become nothing.
        ((400_000, 370_000_000), "0.4 → 370 m lei"),
        ((40_000, 370_653_210), "0.04 → 370.7 m lei"),
        ((94_400_000, 1_200_000_000), "0.094 → 1.2 bn lei"),
        ((-4_000, 370_653_210), f"{MINUS}0.004 → 370.7 m lei"),
        ((400, 370_653_210), "<0.001 → 370.7 m lei"),
        ((-400, 370_653_210), f">{MINUS}0.001 → 370.7 m lei"),
        ((0, 370_653_210), "0 → 370.7 m lei"),
        # A year without a value, also as the last one: the unit stays with a number.
        ((5_000, None, 7_000), "5,000 → – → 7,000 lei"),
        ((5_000, 6_000, None), "5,000 → 6,000 lei → –"),
        ((None, 0, 5), "– → 0 → 5 lei"),
        # Nothing to say.
        ((0, 0, None), None),
        ((None, None), None),
    ],
)
def test_a_row_has_one_unit_and_hides_no_small_value(values, expected):
    assert row("total_equity", *values) == expected


@pytest.mark.parametrize(
    ("years", "expected"),
    [
        (({"net_profit": 9, "net_loss": 0}, {"net_profit": 0, "net_loss": 5}), f"9 → {MINUS}5 lei"),
        (({"net_loss": 9}, {"net_profit": 5}), f"{MINUS}9 → 5 lei"),
        (({"net_profit": 9, "net_loss": 0}, {"net_profit": 0, "net_loss": 0}), "9 → 0 lei"),
        # Without a loss of zero, a profit of zero does not say what happened.
        (({"net_profit": 9}, {"net_profit": 0}), "9 lei → –"),
        (({"net_profit": 0, "net_loss": 0}, {"cash": 5}), "0 lei → –"),
        (({"net_profit": 0}, {"net_loss": 0}), None),
    ],
)
def test_profit_and_loss_are_one_row(years, expected):
    assert rows(dict(zip((2024, 2025), years, strict=True))).get("Net result") == expected


@pytest.mark.parametrize(
    ("debt", "equity", "assets", "expected"),
    [
        ((90, 90), (300, -5), (240, 240), ("0.30x → negative equity", "2.67x → 2.67x")),
        ((90, 90), (0, 300), (240, 240), ("zero equity → 0.30x", "2.67x → 2.67x")),
        # The same words for all years are said once.
        ((90, 90), (-3, -5), (240, 240), ("negative equity", "2.67x → 2.67x")),
        ((0, 90), (300, 300), (240, 240), ("0.00x → 0.30x", "no debt → 2.67x")),
        ((0, 0), (300, 300), (240, 240), (None, "no debt")),
        ((90, None), (300, 300), (240, 240), ("0.30x → –", "2.67x → –")),
        ((1, 90), (9_000, 300), (240, 240), ("<0.01x → 0.30x", "240.00x → 2.67x")),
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
        "Revenue": "0 → 0 → 0 lei",
        "Net result": "0 → 0 → 0 lei",
        "Debt / equity": "zero equity",
        "Current assets / debt": "no debt",
    }
    assert rows({2025: zeros}, "ro")["Cifra de afaceri"] == "0 lei"
    assert rows({2024: {"net_revenue": 0}, 2025: {"cash": 5}})["Revenue"] == "0 lei → –"
    # What is not known is not said to be zero.
    assert not {"Revenue", "Net result"} & set(rows({2025: {"cash": 5}}))


def test_groups_and_details_without_figures_are_left_out():
    text = read(make(financials({2025: {"cash": 500, "total_income": 0}})), "finances")
    assert "Results" not in text and "financed" not in text and "Employees" not in text and "Revenue" not in text
    # A detail is only marked as one under what it is a part of.
    assert "What it owns\nCash and bank: 500\u00a0lei\n" in text


@pytest.mark.parametrize(("lang", "said"), [("en", "All the figures are zero."), ("ro", "Toate cifrele sunt zero.")])
def test_nothing_but_zeros_and_neither_revenue_nor_result(lang, said):
    zeros = {"total_equity": 0, "cash": 0}
    text = read(make(financials({2024: zeros, 2025: zeros})), "finances", lang)
    assert f"2024\u00a0→ 2025\n\n{said}\n\n🏛" in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_pdf_is_mentioned_only_if_something_was_rounded(lang):
    said = TEXTS[lang]["chat.exact"]
    for value, rounded in ((99_999, False), (100_000, False), (100_010, True), (1_500_000, False), (1_234_567, True)):
        assert (said in read(make(financials({2025: {"cash": value}})), "finances", lang)) == rounded
    # Only one of the values.
    assert said in read(make(financials({2024: {"cash": 1}, 2025: {"cash": 2_000_000}})), "finances", lang)


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_a_long_row_breaks_only_after_an_arrow(lang):
    text = read(make(financials(LARGE | {2025: LARGE[2025] | {"total_equity": -5}}), lang=lang), "finances", lang)
    lines = [line.split(": ", 1)[-1] for line in text.split("🏛")[0].splitlines() if "→" in line]
    assert len(lines) == 15
    for line in lines:
        assert re.fullmatch(r"[^ ]+\u00a0→ [^ ]+\u00a0→ [^ ]+", line), line


def test_a_year_that_was_not_checked_is_said_and_not_shown():
    text = read(make(partly({2023: YEAR, 2025: YEAR})), "finances").replace("\u00a0", " ")
    assert "2023 → 2025\n⚠️ The balance sheet for 2024 could not be checked.\n\nResults\n" in text
    assert "Revenue: 1 → 1 m lei\n" in text and "–" not in text


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize("balance", [None, failed("anaf_financials"), financials({})])
def test_tax_debts_are_never_said_to_be_absent(lang, balance):
    text = raw(make(balance), "finances", lang)
    assert '<a href="https://www.anaf.ro/restante/">' in text and TEXTS[lang]["tax.note"] in text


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
        assert line == (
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
            "Matched by name. Fetched over an unencrypted connection.",
        ),
        "ro": (
            "⚖️ Dosare în instanță\n",
            "Dosare găsite: 7\nCăutare începând cu: 23.12.2023\n",
            "Pornite de companie: 1\nPornite împotriva companiei: 3\nDosare de insolvență ale companiei: 1\n",
            "Pe categorii\nLitigii cu profesioniştii: 4\nCivil: 3\n",
            "Identificate după nume. Preluate printr-o conexiune necriptată.",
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
        assert f"• <code>{name}</code>\n" in text
    assert text.index(SUING_PERSON) < text.index(TEXTS[lang]["details.creditors"]) < text.index(CREDITOR)
    for key in ("chat.no_proof", "chat.same_name", "details.appeal_note", "details.creditors_note"):
        assert text.count(TEXTS[lang][key]) == 1, key
    assert ("latest filed on 3 February 2026" if lang == "en" else "cel mai nou din 03.02.2026") in shown(text)
    assert TEXTS[lang]["report.matched_by_name"] in text and TEXTS[lang]["report.unencrypted"] in text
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
    assert "• <code>000" in text and "• <code>009" not in text and text.count("The PDF has all of them.") == 2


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
    assert TEXTS["en"]["details.not_in_report"] in read(make(cases=old), section)


# --- Representatives and sources ---


def test_the_representatives():
    text = raw(make(), "people")
    assert f"• <code>{PERSON}</code>\n  administrator\n" in text
    assert "• <code>PERSOANA DOI</code>\n  judicial liquidator\n" in text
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
    assert "Could not be checked." in text and TEXTS["en"]["details.not_in_report"] not in text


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
    assert all(len(row) == 2 for row in rows[:-2]) and len(rows[-2]) in (1, 2)
    return [messages.parse_callback(b.callback_data).section for row in rows[:-1] for b in row]


NONE = represented(people=[])


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"cases": detailed_courts()}, ["finances", "courts", "suing", "people", "sources"]),
        # Nothing found.
        ({}, ["finances", "people", "sources"]),
        ({"people": NONE}, ["finances", "sources"]),
        ({"balance": financials({}), "people": NONE}, ["finances", "sources"]),
        # Cases, but nobody who sues.
        ({"cases": detailed_courts(suing=[], creditors=[])}, ["finances", "courts", "people", "sources"]),
        # Somebody who is not named.
        *(
            (
                {"cases": detailed_courts(**{"suing": [], "creditors": []} | missing)},
                ["finances", "courts", "suing", "people", "sources"],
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
        ({"cases": failed("courts")}, ["finances", "courts", "suing", "people", "sources"]),
        ({"cases": courts(partial=True)}, ["finances", "courts", "suing", "people", "sources"]),
        (
            {"cases": courts().model_copy(update={"overview": None})},
            ["finances", "courts", "suing", "people", "sources"],
        ),
        *(
            ({"people": represented(status, people=[])}, ["finances", "people", "sources"])
            for status in ("partial", "unavailable", "failed", "not_imported")
        ),
        ({"people": NONE, "registered": failed("registry")}, ["finances", "people", "sources"]),
    ],
)
def test_there_is_a_button_for_each_section_with_something_in_it(values, expected):
    assert offered(**values) == expected


def test_an_old_button_opens_a_section_that_has_none_now():
    """It is then there, marked as open, until it is closed."""
    values = {"people": NONE}
    assert offered("suing", **values) == ["finances", "brief", "sources", "brief"]
    assert "Nobody." in read(make(**values), "suing")
    assert offered("people", **values) == ["finances", "brief", "sources", "brief"]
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
    ):
        assert f"\n{line}\n" in text
    assert "Matched by name. Fetched over an unencrypted connection." in text
    page = '<a href="https://source.example/page">source.example</a>'
    # The date of the data only where it is another one.
    assert text.count(f"🔗 {page} · retrieved 23 December 2026\n") == 2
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
    assert raw(report.model_copy(update={"results": results}), "sources").count("<a href=") == 4


# --- Every section ---

REPORTS = {
    "full": {"cases": detailed_courts()},
    "failed": {
        "balance": failed("anaf_financials"),
        "cases": failed("courts"),
        "registered": failed("registry"),
        "people": represented("failed", people=[], file_date=None),
    },
    "empty": {"balance": financials({}), "people": represented(people=[])},
}


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize("section", ["brief", *messages.SECTIONS])
@pytest.mark.parametrize("kind", REPORTS)
def test_every_section_has_the_company_the_date_and_the_disclaimer(kind, section, lang):
    text = raw(make(**REPORTS[kind], lang=lang), section, lang)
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
    text = raw(make(cases=cases, people=people, registered=registered, name=HOSTILE), section)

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
    text = raw(make(cases=cases, people=people, name=long), section)
    assert len(shown(text).encode("utf-16-le")) // 2 <= 4096


def test_the_date_of_retrieval_is_that_in_romania():
    """Late in the evening it is already the next day in Romania."""
    late = datetime(2026, 12, 23, 23, tzinfo=UTC)
    result = SourceResult(
        source="courts",
        status="ok",
        facts=[fact("courts", "case_count", 0, as_of=date(2026, 12, 24)).model_copy(update={"retrieved_at": late})],
    )
    assert "retrieved 24 December 2026\n" in read(make(cases=result), "sources")
