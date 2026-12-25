"""Two or three companies side by side: which messages ask for it, and the rows of the table.

The table holds names and text from the sources, so nothing here is for Claude or for a log. It ranks nothing.
"""

import re
from collections.abc import Callable, Sequence
from typing import NamedTuple

from company_check.cui import InvalidCui, parse_cui
from company_check.details import FLAG_MARKS, figures_by_year, net_results
from company_check.models import Refusal, Report, SourceResult
from company_check.presentation import BUCHAREST, day, no_flags, result_notes
from company_check.rules import checked_balance_years
from company_check.texts import TEXTS, Lang, signed_amount

# The most companies in one comparison.
MOST = 3
_SEPARATORS = re.compile(r"[\s,;]+")
# The figures of the table, after the newest year, and the text that names each.
_FIGURES = ("net_revenue", "net_result", "total_equity", "total_debt", "employees")


class Column(NamedTuple):
    cui: int
    # None: there is no report.
    name: str | None
    # When it was checked, and what it lacks.
    info: list[str]


class Row(NamedTuple):
    label: str
    # For each column, the lines of its cell.
    cells: list[list[str]]


class Table(NamedTuple):
    columns: list[Column]
    rows: list[Row]
    notes: list[str]


def _cui(text: str) -> int | None:
    try:
        return parse_cui(text)
    except InvalidCui:
        return None


def cuis_in(text: str) -> list[int] | None:
    """The CUIs that the text consists of, each once. None: it has something else too, or nothing."""
    found, label = [], ""
    for token in filter(None, _SEPARATORS.split(text)):
        cui = _cui(label + token)
        if cui is not None:
            found.append(cui)
            label = ""
        elif any(char.isdigit() for char in token):
            return None
        else:
            # "RO", "CUI:" or a sign, which belongs to the number after it.
            label += token
    # A word or label without a number after it.
    if any(char.isalnum() for char in label):
        return None
    return list(dict.fromkeys(found)) or None


def companies_in(text: str) -> list[int] | None:
    """The CUIs of a message that has more than one. None: it is not such a message.

    What the parser reads as one CUI, such as "RO 1439 9840", stays one.
    """
    if _cui(text) is not None:
        return None
    found = cuis_in(text)
    tokens = [token for token in _SEPARATORS.split(text) if any(char.isdigit() for char in token)]
    return found if found and len(tokens) > 1 else None


def _newest(sheets: SourceResult) -> tuple[int | None, dict[str, int]]:
    """The newest year with figures, and its figures."""
    values = {**figures_by_year(sheets), "net_result": net_results(sheets)}
    years = [year for key in values for year in values[key]]
    if not years:
        return None, {}
    year = max(years)
    return year, {key: values[key][year] for key in values if year in values[key]}


def _state(report: Report, lang: Lang) -> list[str]:
    texts = TEXTS[lang]
    risk, registry = report.risk, report.result("registry")
    reasons = [reason.code for reason in risk.reasons] if risk else []
    unchecked = not risk or "state_unchecked" in reasons
    if risk and risk.level == "state":
        lines = [f"🔴 {texts[f'flag.{code}.title']}" for code in reasons if code != "state_unchecked"]
    elif registry and registry.status == "ok" and not registry.partial:
        statuses = dict.fromkeys(str(fact.value) for fact in registry.facts if fact.key == "status")
        lines = [", ".join(statuses)] if statuses else []
    else:
        return [texts["compare.not_checked"]]
    if unchecked:
        lines.append(texts["compare.not_all_checked" if lines else "compare.not_checked"])
    return lines or ["—"]


def _level(report: Report, lang: Lang) -> str:
    texts = TEXTS[lang]
    if (risk := report.risk) is None or risk.level == "state":
        return "—"
    if any(reason.code in ("failed", "partial") for reason in risk.reasons):
        return texts["compare.not_checked"]
    return texts[f"risk.level.{risk.level}"]


def _financials(report: Report, lang: Lang) -> list[list[str]]:
    """The cells of the newest year and of its figures."""
    texts = TEXTS[lang]
    sheets = report.result("anaf_financials")
    year, values = _newest(sheets)
    if year is None:
        unchecked = sheets.status == "failed" or sheets.partial
        return [[texts["compare.not_checked"] if unchecked else "—"] for _ in range(len(_FIGURES) + 1)]
    newest = [str(year)]
    asked = checked_balance_years(report.created_at.astimezone(BUCHAREST).date())[-1]
    # A newer balance sheet may be there.
    if sheets.partial and asked > year:
        newest.append(texts["compare.year_not_checked"].format(year=asked))
    return [newest, *([signed_amount(values[key], lang) if key in values else "—"] for key in _FIGURES)]


def _against(report: Report, lang: Lang) -> list[str]:
    texts = TEXTS[lang]
    cases = report.result("courts")
    seen = cases.overview
    # None among those that were found says nothing when not all were.
    if cases.status == "failed" or seen is None or (cases.partial and not seen.against):
        return [texts["compare.not_checked"]]
    return [str(seen.against), *([texts["compare.not_all_checked"]] if cases.partial else [])]


def _flags(report: Report, lang: Lang) -> list[str]:
    texts = TEXTS[lang]
    lines = [f"{FLAG_MARKS[flag.severity]} {texts[f'flag.{flag.code}.title']}" for flag in report.flags]
    if not lines:
        return [no_flags(report, lang)]
    if no_flags(report, lang) != texts["report.no_flags"]:
        lines.append(texts["compare.not_all_checked"])
    return lines


def _info(report: Report, lang: Lang) -> list[str]:
    texts = TEXTS[lang]
    lines = [texts["report.checked_on"].format(date=day(report.created_at, lang))]
    failed = [texts[f"source.{r.source}"] for r in report.results if r.status == "failed"]
    partial = [texts[f"source.{r.source}"] for r in report.results if r.partial and r.status != "failed"]
    registry = report.result("registry")
    if registry.representatives and registry.representatives.status in ("failed", "not_imported"):
        failed.append(texts["gaps.people"])
    for key, sources in (("gaps.failed", failed), ("gaps.partial", partial)):
        if sources:
            lines.append(f"⚠️ {texts[key].format(sources=', '.join(sources))}")
    return [*lines, *(f"⚠️ {note}" for note in result_notes(report, registry, lang))]


def _column(report: Report, lang: Lang, clean: Callable[[str], str]) -> list[list[str]]:
    state = [clean(line) for line in _state(report, lang)]
    return [state, [_level(report, lang)], *_financials(report, lang), _against(report, lang), _flags(report, lang)]


def table(
    outcomes: Sequence[tuple[int, Report | Refusal | None]], lang: Lang, clean: Callable[[str], str] = str
) -> Table:
    """The comparison of these companies. Of each its CUI, and its report, why it has none, or None if the check failed.

    A report must be a fresh one, with every source. `clean` is applied to text from a source.
    """
    texts = TEXTS[lang]
    labels = [
        texts["compare.state"],
        texts["risk.line"],
        texts["compare.year"],
        *(texts[f"finances.{key}"] for key in _FIGURES),
        texts["compare.against"],
        texts["report.flags"],
    ]
    columns, cells, reports = [], [], []
    for cui, outcome in outcomes:
        if isinstance(outcome, Report):
            reports.append(outcome)
            columns.append(Column(cui, outcome.company.name, _info(outcome, lang)))
            cells.append(_column(outcome, lang, clean))
        else:
            why = texts["bot.failed" if outcome is None else f"refusal.{outcome.reason}"]
            columns.append(Column(cui, None, []))
            cells.append([[why], *(["—"] for _ in labels[1:])])
    rows = [Row(label, [column[number] for column in cells]) for number, label in enumerate(labels)]

    notes = []
    if reports:
        notes.append(f"{texts['compare.against']}: {texts['report.matched_by_name']}")
    levels = {report.risk.level for report in reports if report.risk}
    measured = [level for level in ("high", "medium", "low") if level in levels]
    for level in measured:
        name = f"{texts['risk.line']} – {texts[f'risk.level.{level}']}"
        notes.append(f"{name}: {texts[f'risk.frequency.{level}']}")
    if measured:
        notes.append(texts["risk.limits"])
    return Table(columns, rows, notes)
