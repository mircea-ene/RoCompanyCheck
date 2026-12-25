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
_SEPARATORS = re.compile(r"((?:[\s,;/]|(?<![^\W\d_])(?:și|şi|si|and)(?![^\W\d_]))+)", re.IGNORECASE)
# Between two CUIs, these say that they are two, and so does a word. A space can also be inside one.
_PARTING = re.compile(r"[,;/\n\r]|[^\W\d_]")
# A number of no more digits than this can be a group of thousands of one CUI.
_THOUSANDS = 3
# A number of this many digits is not a piece of one CUI written with spaces.
_WHOLE = 6
# A CUI written with spaces inside is not read from more digits than this, if each piece is a CUI by itself.
_JOINED_DIGITS = 8
# The most of the registry's words in a cell.
_STATUS_LIMIT = 100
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


def _tokens(text: str) -> list[str] | None:
    """The pieces of the text, with what separates them in between.

    None: it starts or ends with a word such as "and".
    """
    tokens = _SEPARATORS.split(text)
    for end, separator in ((0, 1), (-1, -2)):
        if len(tokens) > 1 and not tokens[end] and any(char.isalpha() for char in tokens[separator]):
            return None
    return tokens


def _pieces(text: str) -> tuple[list[int], bool] | None:
    """The CUIs that the text consists of, and whether a comma, semicolon or new line parts any two of them.

    None: it has something else too, or nothing.
    """
    found, label, parting, parted = [], "", False, False
    for number, token in enumerate(_tokens(text) or []):
        if number % 2:
            parting = parting or bool(_PARTING.search(token))
            continue
        cui = _cui(label + token)
        if cui is not None:
            parted = parted or bool(found and parting)
            found.append(cui)
            label, parting = "", False
        elif any(char.isdigit() for char in token):
            return None
        else:
            # "RO", "CUI:" or a sign, which belongs to the number after it.
            label += token
    # A word or label without a number after it.
    if not found or any(char.isalnum() for char in label):
        return None
    return found, parted


def _parts(text: str) -> list[str] | None:
    """The text cut at commas, semicolons, slashes, new lines and words, but not at spaces. Each part has a number.

    None: it is not made of such parts.
    """
    parts = [""]
    for number, token in enumerate(_tokens(text) or []):
        if number % 2 and _PARTING.search(token) and any(char.isdigit() for char in parts[-1]):
            parts.append("")
        else:
            # A space inside a CUI, or a label such as "CUI/CIF", which belongs to the number after it.
            parts[-1] += " " if number % 2 else token
    if not any(char.isdigit() for char in parts[-1]):
        if any(char.isalnum() for char in parts.pop()):
            return None
    return parts or None


def _in_groups(text: str) -> list[int] | None:
    """The CUIs of a text such as "14 399 840, 19", where some are written with spaces inside."""
    cuis = [_cui(part) for part in _parts(text) or []]
    return cuis if len(cuis) > 1 and None not in cuis else None


def cuis_in(text: str) -> list[int] | None:
    """The CUIs that the text consists of, each once. None: it has something else too, or nothing."""
    pieces = _pieces(text)
    found = pieces[0] if pieces else _in_groups(text)
    return list(dict.fromkeys(found)) if found else None


def companies_in(text: str) -> list[int] | None:
    """The CUIs of a message that has more than one. None: it is not such a message.

    If only spaces part the pieces, and they join into a CUI of no more than 8 digits, such as "RO 1439 9840", it is
    that one.
    """
    pieces = _pieces(text)
    if pieces is None:
        return cuis_in(text)
    found, parted = pieces
    if len(found) < 2:
        return None
    if not parted and sum(len(str(cui)) for cui in found) <= _JOINED_DIGITS and _cui(text) is not None:
        return None
    return list(dict.fromkeys(found))


def mistyped_in(text: str) -> str | None:
    """The digits of the first number in the text that looks like a CUI but has a wrong check digit."""
    if len([token for token in _SEPARATORS.split(text)[::2] if any(char.isdigit() for char in token)]) > 1:
        return mistyped_among(text)
    return _wrong(text)


def _wrong(text: str) -> str | None:
    """The digits of the text, if it is a CUI with a wrong check digit."""
    try:
        parse_cui(text)
    except InvalidCui as error:
        if error.reason == "check_digit":
            return "".join(filter(str.isdigit, text))
    return None


def mistyped_among(text: str) -> str | None:
    """The digits of the first wrong number of a text that consists of several CUIs, some with a wrong check digit.

    None: it is not such a text, or it is unclear which digits make one CUI. A right CUI is never called wrong
    because it is written in groups.
    """
    parts = _parts(text) or []
    wrong, lengths = None, []
    for part in parts:
        numbers = re.findall(r"[0-9]+", part)
        lengths += map(len, numbers)
        if _cui(part) is not None:
            continue
        if len(numbers) == 1 or (len(parts) > 1 and max(map(len, numbers)) < _WHOLE):
            # One number, or one written in groups.
            if (found := _wrong(part)) is None:
                return None
        else:
            # Only spaces part these numbers, so each must be a CUI by itself, or long enough to be a whole one.
            pieces = [token for token in part.split() if any(char.isdigit() for char in token)]
            if any(_cui(piece) is None and len("".join(filter(str.isdigit, piece))) < _WHOLE for piece in pieces):
                return None
            bad = [piece for piece in pieces if _cui(piece) is None]
            if any(_wrong(piece) is None for piece in bad):
                return None
            if not bad:
                continue
            found = _wrong(bad[0])
        wrong = wrong or found
    if len(lengths) < 2 or sum(length <= _THOUSANDS for length in lengths) > 1:
        return None
    return wrong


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
        statuses = ", ".join(dict.fromkeys(str(fact.value) for fact in registry.facts if fact.key == "status"))
        if len(statuses) > _STATUS_LIMIT:
            statuses = f"{statuses[: _STATUS_LIMIT - 1]}…"
        lines = [statuses] if statuses else []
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
