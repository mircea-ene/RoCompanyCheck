"""Builders of source results for the tests of rules and summaries."""

from datetime import UTC, date, datetime

from company_check.models import CaseKey, Fact, SourceResult

TODAY = date(2026, 12, 23)


def fact(source: str, key: str, value, number: int | None = None, as_of: date = TODAY) -> Fact:
    return Fact(
        id=f"{source}.{key}" if number is None else f"{source}.{key}.{number}",
        key=key,
        value=value,
        source=source,
        source_url="https://source.example/page",
        retrieved_at=datetime(2026, 12, 23, 10, tzinfo=UTC),
        as_of=as_of,
    )


def company(**values) -> SourceResult:
    values = {
        "name": "EXEMPLU SRL",
        "registration_status": "INREGISTRAT din data 23.10.1997",
        "registration_date": "1997-10-23",
        "vat_payer": True,
        "inactive": False,
        "address": "STR. SECRETA 9",
    } | values
    # As from the source, a blank value is no fact.
    values = {key: value for key, value in values.items() if value is not None}
    return SourceResult(
        source="anaf_company", status="ok", facts=[fact("anaf_company", key, value) for key, value in values.items()]
    )


def financials(years: dict[int, dict[str, int]], **options) -> SourceResult:
    facts = [
        fact("anaf_financials", key, value, year, date(year, 12, 31))
        for year, values in years.items()
        for key, value in values.items()
    ]
    return SourceResult(source="anaf_financials", status="ok" if facts else "not_found", facts=facts, **options)


def registry(*statuses: tuple[int, str]) -> SourceResult:
    facts = []
    for number, (code, name) in enumerate(statuses, 1):
        facts.append(fact("registry", "status_code", code, number, date(2026, 12, 3)))
        facts.append(fact("registry", "status", name, number, date(2026, 12, 3)))
    return SourceResult(source="registry", status="ok", facts=facts)


def courts(*cases: dict[str, str], unclear: int = 0, unclear_insolvencies: int = 0, partial: bool = False):
    """Each case is given by its keys without `case_`. As from the source, only the first 20 are listed."""
    facts = [
        fact("courts", "case_count", len(cases)),
        fact("courts", "own_insolvency_count", sum(case.get("insolvency") == "own" for case in cases)),
        fact("courts", "unclear_match_count", unclear),
        fact("courts", "unclear_insolvency_count", unclear_insolvencies),
        fact("courts", "searched_from", "2023-12-23"),
    ]
    for number, case in enumerate(cases[:20], 1):
        facts += [fact("courts", f"case_{key}", value, number) for key, value in case.items()]
    keys = [
        CaseKey(case["number"], case["court"], case.get("insolvency") == "own", date.fromisoformat(case["date"]))
        for case in cases
        # Some tests of single facts leave the date out, which the source never does.
        if case.get("date")
    ]
    return SourceResult(source="courts", status="ok", facts=facts, partial=partial, case_keys=keys)


def own_case(day: str, number: str = "1234/3/2025") -> dict[str, str]:
    return {
        "number": number,
        "court": "TribunalulBUCURESTI",
        "date": day,
        "category": "Faliment",
        "role": "Debitor",
        "insolvency": "own",
    }


def creditor_case(day: str = "2025-05-05") -> dict[str, str]:
    return {
        "number": "77/3/2025",
        "court": "TribunalulCLUJ",
        "date": day,
        "category": "Faliment",
        "role": "Creditor",
        "insolvency": "other",
    }


HEALTHY_YEAR = {
    "net_revenue": 1_000_000,
    "net_profit": 50_000,
    "net_loss": 0,
    "total_equity": 300_000,
    "total_debt": 90_000,
    "employees": 12,
}


def healthy() -> list[SourceResult]:
    return [
        company(),
        financials({2025: HEALTHY_YEAR, 2024: HEALTHY_YEAR}),
        courts(),
        registry((1048, "funcțiune")),
    ]


def all_facts(results: list[SourceResult]) -> list[Fact]:
    return [fact for result in results for fact in result.facts]
