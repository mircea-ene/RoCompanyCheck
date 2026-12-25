"""Two or three companies side by side: what counts as a comparison, its table, and the message."""

import re
from datetime import UTC, date, datetime

import pytest
from facts import HEALTHY_YEAR, company, courts, detailed_courts, financials, registry, sanctions

from company_check import compare, messages
from company_check.models import SOURCES, Company, Refusal, Report, SourceResult
from company_check.risk import assess
from company_check.rules import evaluate
from company_check.texts import TEXTS

TODAY = date(2026, 12, 23)
LONG_NAME = "EXEMPLU DE TRANSPORT SI CONSTRUCTII SRL"


@pytest.mark.parametrize(
    ("text", "cuis"),
    [
        ("14399840 19", [14399840, 19]),
        ("RO14399840, RO19", [14399840, 19]),
        ("14399840;19;\n27", [14399840, 19, 27]),
        ("RO 14399840\nCUI: 19", [14399840, 19]),
        ("14399840 , RO - 19.", [14399840, 19]),
        ("14.399.840 19", [14399840, 19]),
        ("14399840 14399840", [14399840]),
        ("14399840, 19, RO19", [14399840, 19]),
        ("14399840 19 27 35", [14399840, 19, 27, 35]),
    ],
)
def test_several_cuis_in_a_message(text, cuis):
    assert compare.companies_in(text) == cuis
    assert compare.cuis_in(text) == cuis


@pytest.mark.parametrize(
    "text",
    [
        # One CUI, however it is written.
        "14399840",
        "RO 1439 9840",
        " RO 1439 9840 ",
        "14.399.840",
        "14,399,840",
        "CUI 14399840",
        "RO-14399840",
        # Names, and what is not only CUIs.
        "EXEMPLU 19",
        "19 EXEMPLU SRL",
        "14399840 si 19",
        "14399840 14399841",
        "14399840 19 RO",
        "",
        " , ; ",
    ],
)
def test_what_is_not_a_comparison(text):
    assert compare.companies_in(text) is None


def test_after_the_command_short_cuis_are_not_read_as_one():
    # "1927" is not a CUI, but "1 9" and the like could be: the command says that they are meant apart.
    assert compare.cuis_in("19 27") == [19, 27]
    assert compare.cuis_in("RO 14399840") == [14399840]
    assert compare.cuis_in("EXEMPLU") is None and compare.cuis_in("") is None


def report(cui=14399840, name="EXEMPLU SRL", years=None, *, created=TODAY, **sources) -> Report:
    found = {
        "anaf_company": company(),
        "anaf_financials": financials(years if years is not None else {2025: HEALTHY_YEAR}),
        "courts": courts(),
        "registry": registry((1048, "funcțiune")),
        "sanctions": sanctions(),
    } | sources
    results = [found[s] if s in found else SourceResult(source=s, status="not_found", facts=[]) for s in SOURCES]
    flags = evaluate(results, created)
    return Report(
        company=Company(cui=cui, name=name, reg_no="J40/1/1997", is_legal_entity=True),
        results=results,
        flags=flags,
        sentences=[],
        created_at=datetime(created.year, created.month, created.day, 10, tzinfo=UTC),
        risk=assess(results, flags, created),
    )


def failed(source: str) -> SourceResult:
    return SourceResult(source=source, status="failed", facts=[])


def cells(table, label: str, lang="en") -> list[str]:
    row = next(row for row in table.rows if row.label == label)
    return ["\n".join(cell) for cell in row.cells]


def labels(lang):
    texts = TEXTS[lang]
    return [
        texts["compare.state"],
        texts["risk.line"],
        texts["compare.year"],
        texts["finances.net_revenue"],
        texts["finances.net_result"],
        texts["finances.total_equity"],
        texts["finances.total_debt"],
        texts["finances.employees"],
        texts["compare.against"],
        texts["report.flags"],
    ]


@pytest.mark.parametrize(
    ("lang", "amount", "loss"), [("en", "1,234,567", "\u22125,000"), ("ro", "1.234.567", "\u22125.000")]
)
def test_the_rows_and_the_newest_year_of_each(lang, amount, loss):
    old = HEALTHY_YEAR | {"net_revenue": 1_234_567, "net_profit": 0, "net_loss": 5_000}
    one = report(years={2024: HEALTHY_YEAR, 2025: old}, courts=detailed_courts())
    two = report(19, years={2023: HEALTHY_YEAR, 2024: HEALTHY_YEAR})

    table = compare.table([(14399840, one), (19, two)], lang)

    assert [row.label for row in table.rows] == labels(lang)
    texts = TEXTS[lang]
    assert cells(table, texts["compare.year"]) == ["2025", "2024"]
    assert cells(table, texts["finances.net_revenue"])[0] == amount
    assert cells(table, texts["finances.net_result"])[0] == loss
    assert cells(table, texts["finances.employees"]) == ["12", "12"]
    assert cells(table, texts["compare.against"]) == ["3", "0"]
    assert cells(table, texts["compare.state"])[1] == "funcțiune"
    assert cells(table, texts["report.flags"])[1] == f"🟠 {texts['flag.no_recent_balance_sheet.title']}"
    assert [column.name for column in table.columns] == ["EXEMPLU SRL", "EXEMPLU SRL"]
    assert any(texts["report.matched_by_name"] in note for note in table.notes)
    assert texts["risk.limits"] in table.notes and any(texts["risk.frequency.low"] in note for note in table.notes)


def test_a_company_in_a_state_is_named_by_it():
    found = report(courts=detailed_courts(), registry=registry((1070, "insolvență")))

    table = compare.table([(14399840, found), (19, report(19))], "en")

    state = cells(table, "State")[0]
    assert TEXTS["en"]["flag.insolvency_status.title"] in state
    assert cells(table, "Insolvency risk") == ["—", "low"]


def test_what_is_missing_is_a_dash():
    sparse = {"net_revenue": 0, "total_equity": 5}
    table = compare.table([(14399840, report(years={2025: sparse})), (19, report(19, years={}))], "en")

    assert cells(table, "Revenue") == ["0", "—"]
    assert cells(table, "Net result") == ["—", "—"]
    assert cells(table, "Employees (average)") == ["—", "—"]
    assert cells(table, "Newest year") == ["2025", "—"]


@pytest.mark.parametrize("lang", ["en", "ro"])
def test_what_could_not_be_checked_is_never_a_zero_or_clean(lang):
    texts = TEXTS[lang]
    unchecked = texts["compare.not_checked"]
    broken = report(anaf_financials=failed("anaf_financials"), courts=failed("courts"), registry=failed("registry"))

    table = compare.table([(14399840, broken), (19, report(19))], lang)

    assert cells(table, texts["compare.state"])[0] == unchecked
    assert cells(table, texts["risk.line"])[0] == unchecked
    for key in ("compare.year", "finances.net_revenue", "finances.net_result", "finances.total_equity"):
        assert cells(table, texts[key])[0] == unchecked
    for key in ("finances.total_debt", "finances.employees", "compare.against"):
        assert cells(table, texts[key])[0] == unchecked
    assert cells(table, texts["report.flags"])[0] == texts["report.no_flags.gaps"]
    assert any(texts["source.courts"] in line for line in table.columns[0].info)


def test_a_partial_answer_is_said_to_be_partial():
    partial = report(
        years={2024: HEALTHY_YEAR},
        anaf_financials=financials({2024: HEALTHY_YEAR}, partial=True),
        courts=courts(partial=True),
    )
    some = report(19, courts=detailed_courts().model_copy(update={"partial": True}))

    table = compare.table([(14399840, partial), (19, some)], "en")

    assert cells(table, "Newest year")[0] == "2024\n2025: not checked"
    assert cells(table, "Cases against") == ["not checked", "3\nnot fully checked"]
    assert cells(table, "State")[1].endswith("not fully checked")


def test_flags_with_gaps_say_that_there_may_be_more():
    found = report(years={2025: HEALTHY_YEAR | {"total_equity": -5}}, courts=failed("courts"))

    text = cells(compare.table([(14399840, found), (19, report(19))], "en"), "Flags")[0]

    assert TEXTS["en"]["flag.negative_equity.title"] in text and text.endswith("not fully checked")


@pytest.mark.parametrize("reason", ["not_found", "not_legal_entity", "unavailable", "daily_limit", None])
def test_a_company_without_a_report_keeps_its_column(reason):
    outcome = Refusal(reason=reason) if reason else None

    table = compare.table([(19, outcome), (14399840, report())], "en")

    why = TEXTS["en"][f"refusal.{reason}" if reason else "bot.failed"]
    assert cells(table, "State") == [why, "funcțiune"]
    assert all(cells(table, row.label)[0] == "—" for row in table.rows[1:])
    assert table.columns[0] == compare.Column(19, None, [])


@pytest.mark.parametrize("lang", ["en", "ro"])
def test_the_message_is_a_table_with_the_full_names_above(lang):
    long = report(name=LONG_NAME)

    sent = messages.comparison(compare.table([(14399840, long), (19, None), (27, report(27))], lang), lang)

    assert isinstance(sent, messages.Rich)
    above, table = sent.split("<table", 1)
    assert LONG_NAME in above and LONG_NAME not in table
    assert '<th align="right">EXEMPLU DE…<br>14399840</th>' in table
    assert '<th align="right">19</th>' in table
    assert TEXTS[lang]["finances.unit"] in table
    assert table.count("<tr>") == 11
    assert TEXTS[lang]["report.disclaimer"] in sent
    for word in ("better", "best", "winner", "mai bun", "câștig"):
        assert word not in sent.lower()


def test_names_from_a_source_are_escaped_and_link_nothing():
    found = report(name="A<B> @x.ro", registry=registry((1048, "<i>@y</i>")))

    sent = messages.comparison(compare.table([(14399840, found), (19, report(19))], "en", clean=messages.inert), "en")

    assert "<B>" not in sent and "@x" not in sent and "<i>@" not in sent and "@y" not in sent


def test_a_button_for_each_report_and_none_for_the_others():
    table = compare.table([(14399840, report()), (19, None), (27, report(27))], "ro")

    keyboard = messages.comparison_keyboard(table, "ro")

    assert [[b.callback_data for b in row] for row in keyboard.inline_keyboard] == [
        ["report:14399840:ro"],
        ["report:27:ro"],
    ]
    assert "EXEMPLU SRL" in keyboard.inline_keyboard[0][0].text
    assert messages.comparison_keyboard(compare.table([(19, None), (27, None)], "ro"), "ro") is None


@pytest.mark.parametrize("lang", ["en", "ro"])
def test_the_longest_comparison_fits_in_a_message(lang):
    bad = {
        "net_revenue": 100_000_000_000,
        "net_loss": 9_000_000_000,
        "total_equity": -9_000_000_000,
        "total_debt": 99_000_000_000,
    }
    worst = report(
        name="É" * 3000,
        years={2024: bad | {"net_revenue": 900_000_000_000}, 2025: bad},
        anaf_company=company(inactive=True, vat_payer=False, deregistered_on="2020-01-01"),
        registry=registry((1070, "insolvență " * 300), (1052, "dizolvare")),
        courts=detailed_courts().model_copy(update={"partial": True}),
        sanctions=sanctions(matches=2),
        vies=failed("vies"),
        tenders=failed("tenders"),
        contracts=failed("contracts"),
        eu_funds=failed("eu_funds"),
    )

    sent = messages.comparison(compare.table([(14399840, worst)] * 3, lang), lang)

    visible = messages.visible_length(re.sub(r"<br>|</t[dhr]>|</p>", " ", sent))
    assert visible <= 4096


@pytest.mark.parametrize("lang", ["en", "ro"])
def test_the_compare_button_and_its_data(lang):
    keyboard = messages.report_keyboard(9999999999, lang, False, 1)

    button = keyboard.inline_keyboard[-2][0]
    assert button.text == TEXTS[lang]["button.compare"]
    assert button.callback_data == f"compare:9999999999:{lang}"
    assert len(button.callback_data.encode()) <= 64


def test_the_compare_data_is_understood():
    assert messages.parse_callback("compare:14399840:ro") == ("compare", 14399840, "ro", 0, "")
