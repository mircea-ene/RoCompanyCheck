"""Fixed rules that turn facts into flags. A flag states what a source shows, never a verdict."""

from datetime import date

from company_check.models import Fact, Flag, SourceResult
from company_check.texts import fold

# Trade registry codes. Only those that state the company's own current status count: requests, suspensions,
# measures against shareholders and the status of a parent company are shown as facts, never as flags.
OPERATING = 1048
DEREGISTERED = 1084
_INSOLVENCY = frozenset({1057, 1070, 1073, 1083, 1105, 1106, 1107, 1121, 1139})
_DISSOLUTION = frozenset({1049, 1052, 1076, 1094, 1098, 1100, 1109, 1113, 1120, 1133, 1145})

_RECENT_CASE_YEARS = 3
# The figures for a year are expected from 1 October of the next year.
_BALANCE_SHEET_MONTH = 10
_BALANCE_YEARS = 3
_SEVERITIES = ("serious", "warning", "info")


def facts_by_id(results: list[SourceResult]) -> dict[str, Fact]:
    """The facts that can be used: from sources that did not fail, and with a value."""
    return {
        fact.id: fact
        for result in results
        if result.status != "failed"
        for fact in result.facts
        if fact.value is not None
    }


def _years_before(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year - years)
    except ValueError:  # 29 February
        return day.replace(year=day.year - years, day=28)


def _company_flags(facts: dict[str, Fact], deregistered: bool) -> list[Flag]:
    flags = []
    inactive, vat_payer = facts.get("anaf_company.inactive"), facts.get("anaf_company.vat_payer")
    if inactive and inactive.value is True:
        ids = [inactive.id, "anaf_company.inactive_since"]
        flags.append(Flag(code="inactive_anaf", severity="serious", fact_ids=[i for i in ids if i in facts]))
    if vat_payer and vat_payer.value is False and not deregistered:
        flags.append(Flag(code="not_vat_payer", severity="info", fact_ids=[vat_payer.id]))
    return flags


def _status_ids(facts: dict[str, Fact], codes: frozenset[int]) -> list[str]:
    """The ids of the registry facts, code and name, of the statuses in `codes`."""
    ids = []
    for fact in facts.values():
        if fact.source == "registry" and fact.key == "status_code" and fact.value in codes:
            ids += [fact.id, fact.id.replace(".status_code.", ".status.")]
    return [i for i in ids if i in facts]


def _deregistration_ids(facts: dict[str, Fact], registry_partial: bool) -> list[str]:
    ids = []
    # A company that moved to another county has both codes, one for each registration.
    # If one of its registrations could not be checked, that may be the one that operates.
    if not registry_partial and not _status_ids(facts, frozenset({OPERATING})):
        ids += _status_ids(facts, frozenset({DEREGISTERED}))
    status = facts.get("anaf_company.registration_status")
    if status and fold(str(status.value)).startswith("radie"):
        ids.append(status.id)
    return ids


def _court_flags(facts: dict[str, Fact], today: date) -> list[Flag]:
    flags = []
    own = [
        fact.id.rpartition(".")[2]
        for fact in facts.values()
        if fact.source == "courts" and fact.key == "case_insolvency" and fact.value == "own"
    ]
    if own:
        dates = [facts[f"courts.case_date.{n}"].value for n in own if f"courts.case_date.{n}" in facts]
        recent = any(date.fromisoformat(str(day)) >= _years_before(today, _RECENT_CASE_YEARS) for day in dates)
        ids = ["courts.own_insolvency_count"]
        for number in own:
            ids += [f"courts.{key}.{number}" for key in ("case_insolvency", "case_number", "case_court", "case_date")]
        flags.append(
            Flag(
                code="insolvency_case",
                severity="serious" if recent else "warning",
                fact_ids=[i for i in ids if i in facts],
            )
        )
    unclear = facts.get("courts.unclear_insolvency_count")
    if unclear and unclear.value > 0:
        flags.append(Flag(code="similar_name_insolvency", severity="info", fact_ids=[unclear.id]))
    return flags


def _sanction_flags(facts: dict[str, Fact]) -> list[Flag]:
    matches = facts.get("sanctions.matches")
    if not matches or matches.value == 0:
        return []
    ids = [fact.id for fact in facts.values() if fact.source == "sanctions"]
    # Only the name is the same, which most often is a coincidence.
    return [Flag(code="sanctions_name_match", severity="warning", fact_ids=ids)]


def _figures(facts: dict[str, Fact]) -> dict[int, dict[str, Fact]]:
    """The balance sheet facts by year and key."""
    years: dict[int, dict[str, Fact]] = {}
    for fact in facts.values():
        if fact.source == "anaf_financials" and fact.as_of:
            years.setdefault(fact.as_of.year, {})[fact.key] = fact
    return years


def _financial_flags(years: dict[int, dict[str, Fact]]) -> list[Flag]:
    if not years:
        return []
    flags = []
    newest = max(years)
    equity, loss = years[newest].get("total_equity"), years[newest].get("net_loss")
    if equity and equity.value < 0:
        flags.append(Flag(code="negative_equity", severity="warning", fact_ids=[equity.id]))
    if loss and loss.value > 0:
        flags.append(Flag(code="net_loss", severity="warning", fact_ids=[loss.id]))
    after, before = years[newest].get("net_revenue"), years.get(newest - 1, {}).get("net_revenue")
    # Down more than 30%, in whole numbers so that exactly 30% is exact.
    if after and before and before.value > 0 and after.value * 10 < before.value * 7:
        flags.append(Flag(code="revenue_drop", severity="warning", fact_ids=[before.id, after.id]))
    return flags


def expected_balance_year(today: date) -> int:
    """The newest year whose balance sheet should be there by now."""
    return today.year - (1 if today.month >= _BALANCE_SHEET_MONTH else 2)


def checked_balance_years(today: date) -> list[int]:
    """The years whose balance sheets a check asks for."""
    return list(range(today.year - _BALANCE_YEARS, today.year))


def _missing_balance_sheet(facts: dict[str, Fact], years: dict[int, dict[str, Fact]], today: date) -> list[Flag]:
    expected = expected_balance_year(today)
    registered = facts.get("anaf_company.registration_date")
    # A company founded after that year has no balance sheet for it.
    if registered and str(registered.value)[:4] > str(expected):
        return []
    if years and max(years) >= expected:
        return []
    ids = [fact.id for fact in years[max(years)].values()] if years else []
    return [Flag(code="no_recent_balance_sheet", severity="warning", fact_ids=ids)]


def evaluate(results: list[SourceResult], today: date) -> list[Flag]:
    """Return the flags that the facts support, the most serious first. Failed sources support none."""
    facts = facts_by_id(results)
    years = _figures(facts)
    deregistration = _deregistration_ids(facts, any(r.source == "registry" and r.partial for r in results))

    flags = _company_flags(facts, deregistered=bool(deregistration))
    for code, ids in (
        ("deregistered", deregistration),
        ("insolvency_status", _status_ids(facts, _INSOLVENCY)),
        ("dissolution_status", _status_ids(facts, _DISSOLUTION)),
    ):
        if ids:
            flags.append(Flag(code=code, severity="serious", fact_ids=ids))
    flags += _court_flags(facts, today)
    flags += _sanction_flags(facts)
    flags += _financial_flags(years)
    checked = any(r.source == "anaf_financials" and r.status != "failed" and not r.partial for r in results)
    if checked and not deregistration:
        flags += _missing_balance_sheet(facts, years, today)
    return sorted(flags, key=lambda flag: _SEVERITIES.index(flag.severity))
