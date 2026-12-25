import html
from datetime import UTC, date, datetime

import pytest
import test_compare
from facts import (
    TODAY,
    company,
    courts,
    financials,
    own_case,
    registry,
)
from fakes import CUI

from company_check import cli, compare, messages, views
from company_check.details import risk_line, risk_section
from company_check.models import Company, Older, Reason, Report, Risk, SourceResult
from company_check.risk import assess
from company_check.rules import evaluate
from company_check.texts import TEXTS

# Assets 1,000,000, no sign met, and debt above the limit under which the level is always low.
BASE = {
    "fixed_assets": 500_000,
    "current_assets": 500_000,
    "receivables": 100_000,
    "cash": 100_000,
    "total_debt": 300_000,
    "net_revenue": 1_000_000,
    "net_loss": 0,
}
BEFORE = BASE | {"net_revenue": 1_000_000}
NO_ASSETS = {"fixed_assets": 0, "current_assets": 0}
DROP = {"net_revenue": 699_999}
ONE_SIGN_FIGURES = {"total_debt": 100_000, "net_loss": 1}


def sheets(newest=None, before=None, year=2025, **options) -> SourceResult:
    return financials({year - 1: BEFORE | (before or {}), year: BASE | (newest or {})}, **options)


def failed(source) -> SourceResult:
    return SourceResult(source=source, status="failed", facts=[])


def results(balance=None, tax=None, cases=None, registered=None) -> list[SourceResult]:
    return [
        tax or company(),
        balance or sheets(),
        cases or courts(),
        registered or registry((1048, "funcțiune")),
    ]


def risk_of(today=TODAY, **values):
    found = results(**values)
    return assess(found, evaluate(found, today), today)


def codes(risk) -> list[str]:
    return [reason.code for reason in risk.reasons]


# --- The points ---


@pytest.mark.parametrize(
    ("newest", "before", "points", "level"),
    [
        ({}, {}, 0, "low"),
        ({"net_loss": 1}, {}, 1, "low"),
        ({"total_debt": 800_000}, {}, 0, "low"),
        ({"total_debt": 800_001}, {}, 1, "low"),
        ({"total_debt": 800_001, "net_loss": 1}, {}, 2, "medium"),
        ({"cash": 9_000}, {}, 0, "low"),
        ({"cash": 8_999}, {}, 1, "low"),
        ({"receivables": 500_000}, {}, 0, "low"),
        ({"receivables": 500_001}, {}, 1, "low"),
        ({"total_debt": 999_999}, {}, 1, "low"),
        ({"total_debt": 1_000_000}, {}, 2, "medium"),
        ({"net_revenue": 700_000}, {}, 0, "low"),
        (DROP, {}, 2, "medium"),
        ({"net_revenue": 0}, {"net_revenue": 0}, 0, "low"),
        ({"net_revenue": 0, "net_loss": 5}, {}, 3, "medium"),
        (DROP | {"net_loss": 1, "total_debt": 900_000}, {}, 4, "medium"),
        (DROP | {"net_loss": 1, "total_debt": 900_000, "cash": 0}, {}, 5, "high"),
        (DROP | {"net_loss": 1, "total_debt": 2_000_000, "cash": 0, "receivables": 600_000}, {}, 7, "high"),
        ({"total_debt": 199_999, "net_loss": 1, "cash": 0, "receivables": 600_000}, {}, 3, "low"),
        ({"total_debt": 200_000, "net_loss": 1, "cash": 0, "receivables": 600_000}, {}, 3, "medium"),
        (NO_ASSETS | {"total_debt": 200_000}, {}, 1, "low"),
        (NO_ASSETS | {"total_debt": 250_000, "net_loss": 1, "cash": 0}, {}, 3, "medium"),
        (NO_ASSETS | {"total_debt": 0, "cash": 0}, {}, 0, "low"),
        ({"fixed_assets": -600_000}, {}, 1, "low"),
        (
            {"fixed_assets": 0, "current_assets": 100_000, "total_debt": 250_000, "receivables": 60_000, "cash": 0}
            | {"net_loss": 1},
            {},
            4,
            "medium",
        ),
        (
            {"fixed_assets": 0, "current_assets": 100_000, "total_debt": 250_000, "receivables": 60_000, "cash": 0}
            | {"net_loss": 1}
            | DROP,
            {},
            6,
            "high",
        ),
    ],
)
def test_the_points_of_the_newest_balance_sheet(newest, before, points, level):
    risk = risk_of(balance=sheets(newest, before))
    assert (risk.points, risk.level) == (points, level)


@pytest.mark.parametrize(
    ("newest", "before", "points", "level"),
    [
        ({}, {}, 3, "medium"),
        ({"net_loss": 1, "total_debt": 900_000}, {}, 5, "high"),
        (DROP, {}, 3, "medium"),
        ({"total_debt": 199_999}, {}, 3, "low"),
    ],
)
def test_no_balance_sheet_for_the_expected_year(newest, before, points, level):
    risk = risk_of(balance=sheets(newest, before, year=2024))
    assert (risk.points, risk.level) == (points, level)
    assert risk.reasons[0].code == "no_balance_sheet" and risk.reasons[0].year == 2025
    assert "revenue_drop" not in codes(risk)


def test_every_sign_is_given_with_its_figures():
    newest = DROP | {"net_loss": 7, "total_debt": 2_000_000, "cash": 5, "receivables": 600_000}

    reasons = risk_of(balance=sheets(newest)).reasons

    assert [(r.code, r.year, r.amounts) for r in reasons] == [
        ("revenue_drop", 2025, [1_000_000, 699_999]),
        ("net_loss", 2025, [7]),
        ("debt_ratio", 2025, [2_000_000, 1_000_000]),
        ("low_cash", 2025, [5, 2_000_000]),
        ("receivables", 2025, [600_000, 1_000_000]),
        ("large_debt", 2025, [2_000_000]),
    ]


def test_small_debts_are_said_and_the_signs_still_listed():
    risk = risk_of(balance=sheets({"total_debt": 100_000, "net_loss": 1}))
    assert (risk.level, codes(risk)) == ("low", ["net_loss", "small_debt"])


def test_without_the_year_before_the_revenue_cannot_fall():
    risk = risk_of(balance=financials({2025: BASE | {"net_revenue": 1}}))
    assert (risk.level, risk.points) == ("low", 0)


def test_older_balance_sheets_are_not_read():
    balance = financials({2025: BASE})
    older = financials({2024: BEFORE | {"net_revenue": 9_000_000}}).facts
    balance = balance.model_copy(update={"older": Older(facts=older, since=2008)})
    assert risk_of(balance=balance).points == 0


# --- The company's state ---


@pytest.mark.parametrize(
    ("values", "code"),
    [
        ({"registered": registry((1070, "x"))}, "insolvency_status"),
        ({"registered": registry((1049, "x"))}, "dissolution_status"),
        ({"registered": registry((1084, "x"))}, "deregistered"),
        ({"tax": company(inactive=True)}, "inactive_anaf"),
        ({"cases": courts(own_case("2025-05-05"))}, "insolvency_case"),
    ],
)
def test_a_serious_state_is_named_instead_of_a_level(values, code):
    for balance in (None, failed("anaf_financials")):
        risk = risk_of(balance=balance, **values)
        assert (risk.level, codes(risk)) == ("state", [code])


def test_an_old_insolvency_case_is_not_a_state():
    assert risk_of(cases=courts(own_case("2019-05-05"))).level == "low"


# --- What cannot be worked out ---


@pytest.mark.parametrize(
    ("values", "reason", "year"),
    [
        ({"balance": failed("anaf_financials")}, "failed", None),
        ({"balance": financials({2025: BASE}, partial=True)}, "partial", 2025),
        ({"balance": financials({2024: BASE}, partial=True)}, "partial", 2025),
        ({"balance": financials({2023: BASE, 2025: BASE}, partial=True)}, "partial", 2025),
        ({"balance": financials({})}, "none", None),
        ({"balance": financials({}), "tax": company(registration_date="2026-03-01")}, "new", None),
        ({"balance": financials({2023: BASE})}, "old", 2023),
    ],
)
def test_why_there_is_no_level(values, reason, year):
    risk = risk_of(**values)
    assert (risk.level, risk.points, codes(risk)) == ("unknown", 0, [reason])
    assert risk.reasons[0].year == year


def test_a_partial_answer_with_both_years_gives_a_level():
    assert risk_of(balance=sheets(partial=True)).level == "low"


def test_the_expected_year_moves_in_october():
    balance = sheets(year=2024)
    assert risk_of(today=date(2026, 9, 30), balance=balance).level == "low"
    assert codes(risk_of(today=date(2026, 10, 1), balance=balance))[0] == "no_balance_sheet"


@pytest.mark.parametrize(
    ("years", "level", "year"),
    [
        # 2025 is asked for and may be there, so without its answer nothing can be told.
        ((2023, 2024), "unknown", 2025),
        ((2024, 2025), "low", None),
        ((2023, 2025), "unknown", 2025),
    ],
)
def test_a_partial_answer_before_october(years, level, year):
    balance = financials(dict.fromkeys(years, BASE), partial=True)

    risk = risk_of(today=date(2026, 9, 15), balance=balance)

    assert risk.level == level
    if year:
        assert [(r.code, r.year) for r in risk.reasons] == [("partial", year)]
    else:
        assert risk.year == 2025


@pytest.mark.parametrize(
    "values",
    [
        {"registered": SourceResult(source="registry", status="not_found", facts=[])},
        {"cases": failed("courts")},
        {"cases": courts(partial=True)},
        {"registered": failed("registry")},
        {"registered": registry((1048, "x")).model_copy(update={"partial": True})},
    ],
)
def test_a_state_that_could_not_be_checked_is_said_beside_the_level(values):
    risk = risk_of(**values)
    assert (risk.level, codes(risk)) == ("low", ["state_unchecked"])


def test_no_court_cases_found_is_an_answer():
    cases = SourceResult(source="courts", status="not_found", facts=[])
    assert codes(risk_of(cases=cases)) == []


@pytest.mark.parametrize(
    ("values", "year"),
    [
        ({}, 2025),
        ({"balance": sheets(year=2024)}, 2024),
        ({"balance": sheets(ONE_SIGN_FIGURES)}, 2025),
        ({"balance": financials({})}, None),
        ({"tax": company(inactive=True)}, None),
    ],
)
def test_the_year_that_the_level_is_based_on(values, year):
    assert risk_of(**values).year == year
    said = {"en": "Based on the balance sheet of {}", "ro": "Pe baza bilanțului din {}"}
    for lang, text in said.items():
        notes = risk_section(report(lang, **values), lang).notes
        based = [note for note in notes if note.startswith(text.format(""))]
        assert based == ([text.format(year)] if year else [])


def test_a_source_that_is_missing_is_not_checked_either():
    found = [company(), sheets()]
    assert codes(assess(found, [], TODAY)) == ["state_unchecked"]


# --- The texts ---


def report(lang="en", **values) -> Report:
    found = results(**values)
    flags = evaluate(found, TODAY)
    others = [SourceResult(source=s, status="not_found", facts=[]) for s in ("vies", "sanctions")]
    return Report(
        company=Company(cui=CUI, name="EXEMPLU SRL", reg_no="J2002000372404", is_legal_entity=True),
        results=[*found, *others],
        flags=flags,
        sentences=[],
        created_at=datetime(2026, 12, 23, 10, tzinfo=UTC),
        risk=assess(found, flags, TODAY),
    )


HIGH = DROP | {"net_loss": 370_000, "total_debt": 1_200_000, "cash": 0}
MEDIUM = {"total_debt": 1_200_000}
ONE_SIGN = {"total_debt": 100_000, "net_loss": 1}


@pytest.mark.parametrize(
    ("values", "english", "romanian"),
    [
        (
            {"balance": sheets(HIGH)},
            "🔴 Insolvency risk: high · 5 risk signs",
            "🔴 Risc de insolvență: mare · 5 semne de risc",
        ),
        (
            {"balance": sheets(MEDIUM)},
            "🟠 Insolvency risk: medium · 2 risk signs",
            "🟠 Risc de insolvență: mediu · 2 semne de risc",
        ),
        (
            {"balance": sheets(ONE_SIGN)},
            "⚪ Insolvency risk: low · 1 risk sign · small debts",
            "⚪ Risc de insolvență: mic · 1 semn de risc · datorii mici",
        ),
        ({}, "⚪ Insolvency risk: low · no risk signs", "⚪ Risc de insolvență: mic · niciun semn de risc"),
        (
            {"balance": financials({})},
            "⚪ Insolvency risk: cannot be worked out",
            "⚪ Risc de insolvență: nu se poate calcula",
        ),
        (
            {"tax": company(inactive=True), "registered": registry((1084, "x"))},
            "🔴 Company state: Inactive at ANAF, Deregistered",
            "🔴 Starea companiei: Inactivă la ANAF, Radiată",
        ),
    ],
)
def test_the_line_of_each_level(values, english, romanian):
    for lang, expected in (("en", english), ("ro", romanian)):
        built = report(lang, **values)
        assert risk_line(built, lang) == expected
        lines = views.view(built, "brief", lang)
        # Right under the company's lines.
        assert lines[2] == expected and lines[3] == ""


WORDS = {
    "en": ("Warning flags: none", "Warning flags", "none"),
    "ro": ("Semnale de avertizare: niciunul", "Semnale de avertizare", "niciunul"),
}


@pytest.mark.parametrize("lang", ["en", "ro"])
def test_a_medium_level_without_flags_in_the_chat_the_command_line_and_a_comparison(lang):
    built = test_compare.report(anaf_financials=sheets(MEDIUM))
    line, heading, none = WORDS[lang]
    assert built.risk.level == "medium" and built.flags == []

    assert f"ℹ️ {line}" in views.view(built, "brief", lang)
    assert f"\n{heading}\n- {none}\n" in cli._report_text(built, lang, False)
    row = next(row for row in compare.table([(CUI, built)], lang).rows if row.label == heading)
    assert row.cells == [[none]]


@pytest.mark.parametrize(
    ("values", "mark"),
    [({}, "✅"), ({"cash": 0}, "ℹ️"), ({"total_debt": 100_000, "cash": 0}, "ℹ️"), (MEDIUM, "ℹ️")],
)
def test_the_tick_beside_no_flags_is_only_for_a_low_level_without_signs(values, mark):
    built = report(balance=sheets(values))
    assert built.flags == []

    assert f"{mark} Warning flags: none" in views.view(built, "brief", "en")


def test_no_tick_beside_a_level_that_cannot_be_worked_out():
    built = report().model_copy(update={"risk": Risk(level="unknown", points=0, reasons=[Reason(code="new")])})

    assert "ℹ️ Warning flags: none" in views.view(built, "brief", "en")


def test_a_report_without_a_level_keeps_the_tick():
    built = report().model_copy(update={"risk": None})

    assert "✅ Warning flags: none" in views.view(built, "brief", "en")


def test_the_section_of_a_high_level():
    section = risk_section(report(balance=sheets(HIGH)), "en")

    assert section.title == "Risk"
    assert [line.text for line in section.lines] == [
        "Insolvency risk: high · 5 risk signs",
        "Revenue down by more than 30%: 1,000,000 lei (2024), then 699,999 lei (2025), \u221230.1%",
        "Net loss: 370,000 lei (2025)",
        "Debt is 120% of assets: 1,200,000 lei of 1,000,000 lei (2025)",
        "Cash is below 3% of debt: 0 lei against 1,200,000 lei (2025)",
        "Debt of at least 1,000,000 lei: 1,200,000 lei (2025)",
    ]
    assert section.notes == [
        "Based on the balance sheet of 2025",
        TEXTS["en"]["risk.frequency.high"],
        TEXTS["en"]["risk.limits"],
    ]


@pytest.mark.parametrize(
    ("newest", "english", "romanian"),
    [
        (HIGH, "about 6 in 100", "aproximativ 6 din 100"),
        (MEDIUM, "about 3 in 100", "aproximativ 3 din 100"),
        ({}, "fewer than 1 in 100", "mai puțin de 1 din 100"),
    ],
)
def test_each_level_has_its_frequency(newest, english, romanian):
    for lang, said in (("en", english), ("ro", romanian)):
        notes = risk_section(report(lang, balance=sheets(newest)), lang).notes
        (frequency,) = [note for note in notes if "100" in note]
        assert said in frequency and notes[-1] == TEXTS[lang]["risk.limits"]


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_a_state_from_a_court_case_says_that_it_was_matched_by_name(lang):
    built = report(lang, cases=courts(own_case("2025-05-05")))
    title, explanation = (TEXTS[lang][f"flag.insolvency_case.{part}"] for part in ("title", "explanation"))
    line = f"{'Company state' if lang == 'en' else 'Starea companiei'}: {title}"

    section = risk_section(built, lang)
    (message,) = messages.split(views.view(built, "risk", lang))

    assert [entry.text for entry in section.lines] == [line, explanation]
    assert views.view(built, "brief", lang)[2] == f"🔴 {line}"
    assert message.count(html.escape(explanation, quote=False)) == 1
    assert f"\n🔴 {line}\n• " in message


@pytest.mark.parametrize(
    ("newest", "shown"),
    [
        ({"total_debt": 800_001}, "Debt is 81% of assets"),
        ({"total_debt": 923_000}, "Debt is 92% of assets"),
        (NO_ASSETS | {"total_debt": 250_000}, "Debt without any assets: 250,000 lei (2025)"),
    ],
)
def test_the_share_of_debt_never_looks_below_its_limit(newest, shown):
    lines = risk_section(report(balance=sheets(newest)), "en").lines
    assert any(line.text.startswith(shown) for line in lines)


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_texts_of_the_notes_and_reasons(lang):
    texts = TEXTS[lang]

    def said(**values) -> str:
        built = report(lang, **values)
        section = risk_section(built, lang)
        return "\n".join([line.text for line in section.lines] + section.notes)

    assert texts["risk.small_debt"] in said(balance=sheets(ONE_SIGN))
    assert texts["risk.state_unchecked"] in said(cases=failed("courts"))
    assert texts["risk.reason.failed"] in said(balance=failed("anaf_financials"))
    assert texts["risk.reason.none"] in said(balance=financials({}))
    assert texts["risk.reason.new"] in said(balance=financials({}), tax=company(registration_date="2026-03-01"))
    assert texts["risk.reason.old"].format(year=2023) in said(balance=financials({2023: BASE}))
    partial = texts["risk.reason.partial"].format(before=2024, year=2025)
    assert partial in said(balance=financials({2025: BASE}, partial=True))
    missing = texts["risk.reason.no_balance_sheet"].format(year=2025, newest=2024)
    assert missing in said(balance=sheets(year=2024))
    state = said(registered=registry((1070, "x")))
    assert texts["flag.insolvency_status.title"] in state and texts["risk.limits"] not in state


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_section_in_the_chat(lang):
    built = report(lang, balance=sheets(HIGH))

    (message,) = messages.split(views.view(built, "risk", lang))

    assert f"📉 <b>{TEXTS[lang]['section.risk']}</b>\n🔴 " in message
    assert "\n• " in message and TEXTS[lang]["risk.limits"] in message
    assert messages.SECTIONS[0] == "risk"
    for word in ("safe", "avoid", "recommend", "sigur", "evitați", "recomand", "✅", "🟢"):
        assert word not in message.lower()


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_a_report_from_before_the_risk_level(lang):
    built = report(lang).model_copy(update={"risk": None})
    stored = built.model_dump_json(exclude={"risk"})
    old = Report.model_validate_json(stored)

    assert old.risk is None and risk_line(old, lang) is None
    assert TEXTS[lang]["risk.line"] not in "\n".join(views.view(old, "brief", lang))
    assert TEXTS[lang]["risk.not_in_report"] in "\n".join(views.view(old, "risk", lang))
    keyboard = views.keyboard(old, lang, watched=False)
    assert keyboard.inline_keyboard[0][0].callback_data == f"open:{CUI}:{lang}:risk"


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_a_preliminary_report_has_no_line(lang):
    built = report(lang).model_copy(update={"risk": None, "pending": ["courts"]})
    built = built.model_copy(update={"results": [r for r in built.results if r.source != "courts"]})
    assert TEXTS[lang]["risk.line"] not in "\n".join(views.view(built, "brief", lang))


def test_the_button_data_is_read_back():
    data = messages.callback_data("open", CUI, "ro", section="risk")
    assert len(data.encode()) <= 64 and messages.parse_callback(data).section == "risk"
