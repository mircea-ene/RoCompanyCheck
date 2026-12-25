from datetime import date

import pytest
from facts import (
    HEALTHY_YEAR,
    TODAY,
    all_facts,
    company,
    courts,
    creditor_case,
    financials,
    healthy,
    own_case,
    registry,
    sanctions,
)

from company_check.models import SourceResult
from company_check.rules import evaluate


def codes(*results: SourceResult, today: date = TODAY) -> dict[str, str]:
    return {flag.code: flag.severity for flag in evaluate(list(results), today)}


def test_a_healthy_company_has_no_flags():
    assert evaluate(healthy(), TODAY) == []


def test_inactive_at_anaf():
    flags = evaluate([company(inactive=True, inactive_since="2024-05-01")], TODAY)
    assert [(flag.code, flag.severity) for flag in flags] == [("inactive_anaf", "serious")]
    assert flags[0].fact_ids == ["anaf_company.inactive", "anaf_company.inactive_since"]


@pytest.mark.parametrize("status", ["RADIERE din data 01.02.2020", "radiere din data 01.02.2020", "RĂDIERE", "RADIET"])
def test_deregistered_by_the_anaf_status(status):
    flags = evaluate([company(registration_status=status)], TODAY)
    assert [(flag.code, flag.severity) for flag in flags] == [("deregistered", "serious")]
    assert flags[0].fact_ids == ["anaf_company.registration_status"]


def test_deregistered_by_the_registry():
    flags = evaluate([company(), registry((1052, "lichidare"), (1084, "radiată"))], TODAY)
    by_code = {flag.code: flag for flag in flags}
    assert by_code["deregistered"].severity == "serious"
    assert by_code["deregistered"].fact_ids == ["registry.status_code.2", "registry.status.2"]


def test_a_company_that_moved_county_is_not_deregistered():
    assert codes(company(), registry((1048, "funcțiune"), (1084, "radiată"))) == {}


def test_a_deregistration_date_alone_is_not_enough():
    assert codes(company(deregistered_on="2020-02-01")) == {}


def test_deregistered_hides_the_flags_that_follow_from_it():
    results = [company(vat_payer=False, registration_status="RADIERE din data 01.02.2020"), financials({})]
    assert codes(*results) == {"deregistered": "serious"}


def test_not_a_vat_payer():
    flags = evaluate([company(vat_payer=False)], TODAY)
    assert [(flag.code, flag.severity, flag.fact_ids) for flag in flags] == [
        ("not_vat_payer", "info", ["anaf_company.vat_payer"])
    ]


@pytest.mark.parametrize("code", [1057, 1070, 1073, 1083, 1105, 1106, 1107, 1121, 1139])
def test_insolvency_status(code):
    flags = evaluate([registry((1048, "funcțiune"), (code, "x"))], TODAY)
    assert [(flag.code, flag.severity) for flag in flags] == [("insolvency_status", "serious")]
    assert flags[0].fact_ids == ["registry.status_code.2", "registry.status.2"]


@pytest.mark.parametrize("code", [1049, 1052, 1076, 1094, 1098, 1100, 1109, 1113, 1120, 1133, 1145])
def test_dissolution_status(code):
    assert codes(registry((1048, "funcțiune"), (code, "x"))) == {"dissolution_status": "serious"}


@pytest.mark.parametrize(
    "code", [1036, 1037, 1038, 1067, 1069, 1074, 1114, 1115, 1119, 1146, 2037, 2053, 2072, 2091, 2093, 2127]
)
def test_other_registry_codes_are_not_flags(code):
    assert codes(registry((1048, "funcțiune"), (code, "x"))) == {}


@pytest.mark.parametrize(
    ("filed", "severity"), [("2026-01-10", "serious"), ("2023-12-23", "serious"), ("2023-12-22", "warning")]
)
def test_insolvency_case(filed, severity):
    assert codes(courts(own_case(filed))) == {"insolvency_case": severity}


def test_one_recent_insolvency_case_is_enough_to_be_serious():
    flags = evaluate([courts(own_case("2025-01-01"), own_case("2010-01-01"), creditor_case())], TODAY)
    assert [(flag.code, flag.severity) for flag in flags] == [("insolvency_case", "serious")]
    assert "courts.own_insolvency_count" in flags[0].fact_ids
    assert {"courts.case_insolvency.1", "courts.case_number.1", "courts.case_date.2"} <= set(flags[0].fact_ids)
    assert not any(fact_id.endswith(".3") for fact_id in flags[0].fact_ids)


def test_a_leap_day_has_a_three_year_limit():
    assert codes(courts(own_case("2025-02-28")), today=date(2028, 2, 29)) == {"insolvency_case": "serious"}


def test_a_case_as_creditor_is_not_a_flag():
    assert codes(courts(creditor_case())) == {}


def test_similar_name_insolvency():
    flags = evaluate([courts(unclear_insolvencies=2)], TODAY)
    assert [(flag.code, flag.severity, flag.fact_ids) for flag in flags] == [
        ("similar_name_insolvency", "info", ["courts.unclear_insolvency_count"])
    ]


def test_negative_equity_and_net_loss_use_the_newest_year():
    bad = HEALTHY_YEAR | {"total_equity": -1, "net_loss": 5, "net_profit": 0}
    flags = evaluate([financials({2024: HEALTHY_YEAR, 2025: bad})], TODAY)
    assert [(flag.code, flag.severity, flag.fact_ids) for flag in flags] == [
        ("negative_equity", "warning", ["anaf_financials.total_equity.2025"]),
        ("net_loss", "warning", ["anaf_financials.net_loss.2025"]),
    ]
    assert codes(financials({2024: bad, 2025: HEALTHY_YEAR})) == {}


def test_zero_equity_is_not_negative():
    assert codes(financials({2025: HEALTHY_YEAR | {"total_equity": 0}})) == {}


@pytest.mark.parametrize(
    ("before", "after", "flagged"), [(1000, 700, False), (1000, 699, True), (1000, 1500, False), (0, 0, False)]
)
def test_revenue_drop(before, after, flagged):
    results = financials(
        {2025: HEALTHY_YEAR | {"net_revenue": after}, 2024: HEALTHY_YEAR | {"net_revenue": before}},
    )
    assert codes(results) == ({"revenue_drop": "warning"} if flagged else {})


def test_revenue_drop_needs_consecutive_years():
    low = HEALTHY_YEAR | {"net_revenue": 1}
    assert codes(financials({2025: low, 2023: HEALTHY_YEAR})) == {}
    # An older drop is no longer news.
    assert codes(financials({2025: low, 2024: low, 2023: HEALTHY_YEAR})) == {}


@pytest.mark.parametrize(
    ("today", "newest", "flagged"),
    [
        (date(2026, 9, 30), 2024, False),
        (date(2026, 9, 30), 2023, True),
        (date(2026, 10, 1), 2024, True),
        (date(2026, 10, 1), 2025, False),
    ],
)
def test_no_recent_balance_sheet(today, newest, flagged):
    flags = evaluate([financials({newest: HEALTHY_YEAR})], today)
    assert [flag.code for flag in flags] == (["no_recent_balance_sheet"] if flagged else [])
    if flagged:
        assert flags[0].severity == "warning"
        assert flags[0].fact_ids == [f"anaf_financials.{key}.{newest}" for key in HEALTHY_YEAR]


def test_no_balance_sheet_at_all():
    flags = evaluate([company(), financials({})], TODAY)
    assert [(flag.code, flag.severity, flag.fact_ids) for flag in flags] == [("no_recent_balance_sheet", "warning", [])]


def test_a_new_company_is_not_expected_to_have_a_balance_sheet():
    assert codes(company(registration_date="2026-03-01"), financials({})) == {}
    assert codes(company(registration_date="2025-03-01"), financials({})) == {"no_recent_balance_sheet": "warning"}


def test_an_incomplete_balance_sheet_answer_is_not_a_missing_balance_sheet():
    assert codes(financials({2020: HEALTHY_YEAR}, partial=True)) == {}
    assert codes(SourceResult(source="anaf_financials", status="ok", facts=[], partial=True)) == {}


def test_failed_sources_raise_no_flags():
    sources = ("anaf_company", "anaf_financials", "courts", "registry")
    assert codes(*(SourceResult(source=source, status="failed", facts=[]) for source in sources)) == {}
    # Not even if facts came with them.
    bad = [
        company(inactive=True),
        financials({2025: HEALTHY_YEAR | {"net_loss": 5}}),
        courts(own_case("2026-01-01"), unclear_insolvencies=1),
        registry((1107, "insolvență")),
    ]
    assert codes(*(result.model_copy(update={"status": "failed"}) for result in bad)) == {}


def test_missing_facts_raise_no_flags():
    assert codes(*(SourceResult(source=source, status="ok", facts=[]) for source in ("anaf_company", "courts"))) == {}
    assert codes() == {}


def test_empty_values_raise_no_flags():
    results = [
        company(registration_status=None, registration_date=None, vat_payer=None, inactive=None),
        financials({2024: dict.fromkeys(HEALTHY_YEAR), 2025: dict.fromkeys(HEALTHY_YEAR)}),
        financials({2025: {"employees": 1}}),
        courts(own_case("2025-01-01") | {"insolvency": None, "date": None}, unclear_insolvencies=None),
        registry((None, None)),
    ]
    assert codes(*results) == {}
    # The case is still on record when only its date is missing.
    assert codes(courts(own_case("2025-01-01") | {"date": None})) == {"insolvency_case": "warning"}


def test_order_and_evidence():
    results = [
        company(vat_payer=False, inactive=True),
        financials({2023: HEALTHY_YEAR | {"net_loss": 5}}),
        courts(own_case("2015-01-01"), unclear_insolvencies=1),
        registry((1107, "insolvență")),
    ]
    flags = evaluate(results, TODAY)
    severities = [flag.severity for flag in flags]
    assert severities == sorted(severities, key=["serious", "warning", "info"].index)
    assert [flag.code for flag in evaluate(results[::-1], TODAY)] == [flag.code for flag in flags]
    known = {fact.id for fact in all_facts(results)}
    assert all(set(flag.fact_ids) <= known for flag in flags)


def test_an_own_insolvency_case_without_a_date_is_not_recent():
    (flag,) = evaluate([courts(own_case(""))], TODAY)
    assert (flag.code, flag.severity) == ("insolvency_case", "warning")


def test_a_struck_off_registration_is_not_the_end_when_another_could_not_be_checked():
    """The company may have moved: its other registration would then show that it operates."""
    only_old = registry((1084, "radiată"), (1107, "insolvență"))

    assert "deregistered" in codes(only_old)
    partly = codes(only_old.model_copy(update={"partial": True}))
    assert "deregistered" not in partly and "insolvency_status" in partly


def test_the_name_of_a_sanctioned_organisation_is_a_warning():
    results = [*healthy()[:-1], sanctions(5)]

    (flag,) = evaluate(results, TODAY)

    assert (flag.code, flag.severity) == ("sanctions_name_match", "warning")
    assert flag.fact_ids == ["sanctions.matches", *(f"sanctions.reference.{number}" for number in (1, 2, 3))]
    # An old list still has the name.
    assert evaluate([*healthy()[:-1], sanctions(1, partial=True)], TODAY)
    lost = sanctions(1).model_copy(update={"status": "failed"})
    assert evaluate([*healthy()[:-1], sanctions()], TODAY) == evaluate([*healthy()[:-1], lost], TODAY) == []
