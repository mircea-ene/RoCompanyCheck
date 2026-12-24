import html
import re
from datetime import UTC, date, datetime

import pytest
from facts import (
    CREDITOR,
    HEALTHY_YEAR,
    MORE_FIGURES,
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
    assert key_figures({2023: YEAR, 2025: YEAR})[:2] == ["📊 Balance sheet for 2025", "Revenue: 1 mn lei"]
    assert key_figures({2025: YEAR}, "ro")[:2] == ["📊 Bilanțul din 2025", "Cifra de afaceri: 1 mil. lei"]
    assert key_figures({2024: YEAR, 2025: YEAR})[:2] == ["📊 2025 compared with 2024", "Revenue: 1 mn lei · 0%"]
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


def table(report: Report, lang="en") -> list[str]:
    (found,) = re.findall(r"<pre>(.*?)</pre>", raw(report, "finances", lang), re.DOTALL)
    return html.unescape(found).splitlines()


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize(
    "scale", [1, 9_000, 1_000_000, 9_999_000, 10_000_000, 999_900_000, 9_999_900_000, 45_000_000_000, 999_999_000_000]
)
def test_the_table_is_aligned_and_fits_a_phone(lang, scale):
    keys = [key for key in YEAR if key != "employees"]
    first = {key: scale for key in keys} | {"employees": 99_999}
    second = {key: -scale for key in keys} | {"employees": 1}
    lines = table(make(financials({2023: first, 2024: second, 2025: {"net_revenue": 0}})), lang)

    assert {len(line) for line in lines} == {len(lines[0])} and len(lines[0]) <= 34
    assert len(lines) == 14 and lines[0].split() == ["2023", "2024", "2025"]
    # Each column ends where its year ends, and something separates it from the one before.
    for year in ("2023", "2024", "2025"):
        end = lines[0].index(year) + 4
        assert all(line[end - 1] != " " and line[end : end + 1] in ("", " ") for line in lines)


def test_the_table_of_a_large_and_of_a_small_company():
    large = {"net_revenue": 8_941_234_567, "net_loss": 370_653_210, "net_profit": 0, "cash": 30_000, "employees": 5934}
    lines = table(make(financials({2025: large})), "ro")
    assert lines == [
        "             2025",
        "Cifra af. 8.941,2",
        "Pierdere    370,7",
        "Numerar      <0,1",
        "Salariați   5.934",
    ]
    assert "Milioane de lei; salariați: număr mediu." in read(make(financials({2025: large})), "finances", "ro")

    small = {"net_revenue": 1_234_567, "total_equity": -40_500, "total_debt": -10, "cash": 0}
    report = make(financials({2025: small}))
    assert table(report) == [
        "           2025",
        "Revenue 1,234.6",
        "Cash          0",
        f"Equity    {MINUS}40.5",
        f"Debt      >{MINUS}0.1",
    ]
    assert "Thousands of lei" in read(report, "finances")


def test_decimals_go_when_they_do_not_fit():
    year = {"total_expenses": 37_930_402_732, "total_debt": 400_000}
    lines = table(make(financials({2024: year, 2025: year})))
    assert lines[1].split() == ["Expenses", "37,930.4", "37,930.4"]
    lines = table(make(financials({2023: year, 2024: year, 2025: year})))
    assert lines[1].split() == ["Expenses", "37,930", "37,930", "37,930"]
    assert lines[2].split() == ["Debt", "<1", "<1", "<1"]


def test_a_missing_figure_is_a_dash():
    lines = table(make(financials({2024: {"cash": 5_000}, 2025: {"net_revenue": 5_000}})))
    assert [line.split()[1:] for line in lines[1:]] == [["–", "5.0"], ["5.0", "–"]]


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_unit_mentions_employees_only_if_they_are_in_the_table(lang):
    word = {"ro": "salariați", "en": "employees"}[lang]
    without = {key: value for key, value in YEAR.items() if key != "employees"}
    assert f"; {word}: " in read(make(), "finances", lang)
    text = read(make(financials({2025: without})), "finances", lang)
    assert word not in text and ("Mii de lei.\n" if lang == "ro" else "Thousands of lei.\n") in text


def test_the_ratios_and_the_tax_debts_are_part_of_the_finances():
    text = read(make(), "finances")
    assert "Total debt / equity\n2024: 0.30x · 2025: 0.30x\n" in text
    assert "Current assets / total debt\n2024: 2.67x · 2025: 2.67x\n" in text
    assert "The exact amounts are in the PDF." in text

    negative = read(make(financials({2024: YEAR, 2025: YEAR | {"total_equity": -5}})), "finances", "ro")
    assert "2024: 0,30x\n2025: fără raport, capitalurile proprii sunt negative\n" in negative


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize("balance", [None, failed("anaf_financials"), financials({})])
def test_tax_debts_are_never_said_to_be_absent(lang, balance):
    text = raw(make(balance), "finances", lang)
    assert '<a href="https://www.anaf.ro/restante/">' in text and TEXTS[lang]["tax.note"] in text


def test_balance_sheets_that_failed_or_do_not_exist():
    for balance, said in ((failed("anaf_financials"), "could not be checked"), (financials({}), "no data found")):
        text = raw(make(balance), "finances")
        assert f"ANAF balance sheets: {said}" in text and "<pre>" not in text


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
    for tag in ("b", "i", "code", "pre", "a", "blockquote"):
        assert len(re.findall(rf"<{tag}[ >]", text)) == text.count(f"</{tag}>")
    # Telegram allows no other formatting around or inside `code` and `pre`.
    assert not re.search(r"<(code|pre)>[^<]*<(?!/\1>)", text)
    assert not re.search(r"<(b|i|a)\b[^>]*>[^<]*<(code|pre)>", text)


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
