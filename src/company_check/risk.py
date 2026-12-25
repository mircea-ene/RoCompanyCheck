"""How likely a company is to become insolvent, by points tested on past insolvencies.

It reads the newest balance sheets, the flags and which sources failed. The older balance sheets are never read.
"""

from datetime import date

from company_check.models import Flag, Reason, Risk, SourceResult
from company_check.rules import checked_balance_years, expected_balance_year, facts_by_id

POINTS = {
    "no_balance_sheet": 3,
    "revenue_drop": 2,
    "net_loss": 1,
    "debt_ratio": 1,
    "low_cash": 1,
    "receivables": 1,
    "large_debt": 1,
}
# The flags that show a state of the company, when they are serious.
_STATE_FLAGS = frozenset(
    {"insolvency_status", "dissolution_status", "deregistered", "inactive_anaf", "insolvency_case"}
)
# With less debt than this the level is low, whatever the points.
_SMALL_DEBT = 200_000
_LARGE_DEBT = 1_000_000
_HIGH, _MEDIUM = 5, 2
# What the company's state is read from, beside ANAF's answer about it.
_STATE_SOURCES = ("courts", "registry")


def assess(results: list[SourceResult], flags: list[Flag], today: date) -> Risk:
    """The level of the company, or its state, or why neither can be told."""
    found = {result.source: result for result in results}
    unchecked = []
    if any(_not_checked(source, found.get(source)) for source in _STATE_SOURCES):
        unchecked = [Reason(code="state_unchecked")]

    state = [Reason(code=f.code) for f in flags if f.code in _STATE_FLAGS and f.severity == "serious"]
    if state:
        return Risk(level="state", points=0, reasons=[*state, *unchecked])

    facts = facts_by_id(results)
    years: dict[int, dict[str, int]] = {}
    for fact in facts.values():
        if fact.source == "anaf_financials" and fact.as_of:
            years.setdefault(fact.as_of.year, {})[fact.key] = fact.value
    expected = expected_balance_year(today)
    if why := _unknown(found.get("anaf_financials"), years, facts, today):
        return Risk(level="unknown", points=0, reasons=[why, *unchecked])

    newest = max(years)
    missing = newest < expected
    before = {} if missing else years.get(newest - 1, {})
    signs = [Reason(code="no_balance_sheet", year=expected)] if missing else []
    signs += _signs(newest, years[newest], before)
    points = sum(POINTS[sign.code] for sign in signs)

    notes = []
    if years[newest].get("total_debt", 0) < _SMALL_DEBT:
        level = "low"
        notes = [Reason(code="small_debt")]
    else:
        level = "high" if points >= _HIGH else "medium" if points >= _MEDIUM else "low"
    return Risk(level=level, points=points, reasons=[*signs, *notes, *unchecked], year=newest)


def _not_checked(source: str, result: SourceResult | None) -> bool:
    if result is None or result.status == "failed" or result.partial:
        return True
    # No court cases is an answer. A company that the registry does not have was not checked there.
    return source == "registry" and result.status == "not_found"


def _unknown(result: SourceResult | None, years: dict[int, dict[str, int]], facts: dict, today: date) -> Reason | None:
    """Why the balance sheets give no level."""
    if result is None or result.status == "failed":
        return Reason(code="failed")
    expected = expected_balance_year(today)
    # A year that could not be checked may be the newest, or the one that the revenue is compared with. The result does
    # not say which year failed, and before October a newer one than the expected may be there.
    asked = checked_balance_years(today)[-1]
    if result.partial and not {asked, asked - 1} <= years.keys():
        return Reason(code="partial", year=asked)
    if not years:
        registered = facts.get("anaf_company.registration_date")
        new = registered and str(registered.value)[:4] > str(expected)
        return Reason(code="new" if new else "none")
    # Only a single missing year was measured.
    if max(years) < expected - 1:
        return Reason(code="old", year=max(years))
    return None


def _signs(year: int, figures: dict[str, int], before: dict[str, int]) -> list[Reason]:
    """The signs that the figures of one year meet. Ratios are compared in whole numbers."""
    debt, cash, receivables, loss = (figures.get(key, 0) for key in ("total_debt", "cash", "receivables", "net_loss"))
    assets = max(figures.get("fixed_assets", 0) + figures.get("current_assets", 0), 0)
    revenue, earlier = figures.get("net_revenue", 0), before.get("net_revenue", 0)
    met = (
        ("revenue_drop", earlier > 0 and revenue * 10 < earlier * 7, [earlier, revenue]),
        ("net_loss", loss > 0, [loss]),
        ("debt_ratio", debt * 5 > assets * 4, [debt, assets]),
        ("low_cash", debt > 0 and cash * 100 < debt * 3, [cash, debt]),
        ("receivables", assets > 0 and receivables * 2 > assets, [receivables, assets]),
        ("large_debt", debt >= _LARGE_DEBT, [debt]),
    )
    return [Reason(code=code, year=year, amounts=amounts) for code, holds, amounts in met if holds]
