"""A report as one Telegram message, which shows either the report itself or one of its sections.

What does not fit is cut at the end of a list, and the message says that the PDF has it.
"""

import html
from collections.abc import Sequence
from datetime import date
from urllib.parse import urlsplit

from aiogram.types import InlineKeyboardMarkup

from company_check.details import (
    AWARD_TITLES,
    COURT_GROUPS,
    FLAG_MARKS,
    RNPM_URL,
    TAX_DEBTS_URL,
    Line,
    awards_section,
    balance,
    creditors_section,
    figures_by_year,
    industry_table,
    net_results,
    people_section,
    periods,
    projects_section,
    risk_line,
    risk_section,
    suing_section,
    tax_section,
)
from company_check.messages import (
    MESSAGE_LIMIT,
    SECTIONS,
    Rich,
    base_section,
    closing_line,
    heading,
    inert,
    report_company_lines,
    report_keyboard,
    safe,
    stamp,
    visible_length,
)
from company_check.models import FLAG_SOURCES, CourtParty, Report, SourceResult
from company_check.presentation import (
    BUCHAREST,
    Page,
    day,
    imported_pages,
    missing_quarters,
    missing_runs,
    not_in_report,
    pages,
    project_dates,
    project_gaps,
    result_line,
    result_notes,
    result_status,
    source_line,
    source_notes,
    status_of,
    summary_texts,
)
from company_check.rules import checked_balance_years
from company_check.texts import TEXTS, Lang, format_date, format_quarter, lei, percent_change, signed_amount

# How many parties, and how many categories of cases, a section lists. Fewer if they would not fit.
_LISTED = (10, 5, 2, 1)
# The most of a name, a role or a category in a list.
_ENTRY_LIMIT = 170
# The same for a name where three lists share a message and only one entry of each fits.
_SHORT_LIMIT = 100
# The most of the name of an activity.
_NAME_OF_ACTIVITY = 250
# The rows of the finances that are there even if they are zero in every year.
_ALWAYS_SHOWN = ("net_revenue", "net_result")
# The percentage in the title of the flag for a fall of the revenue.
_REVENUE_DROP = 30


def view(report: Report, section: str, lang: Lang) -> list[str]:
    """The message that shows this section, or the report itself for "brief"."""
    results = {result.source: result for result in report.results}
    opened = section
    if section == "brief":
        return _brief(report, results, lang)
    if base_section(section) == "finances":
        sheets, section = results["anaf_financials"], "finances"
        if sheets.older is None:
            # A report from before the older years: what it has, under no years.
            if balance(sheets, lang).years:
                return [_finances_table(report, sheets, lang)]
        elif found := periods(sheets):
            return [_period_table(report, sheets, found, _period_index(opened, found), lang)]
        if report.comparison and report.comparison.industry:
            return [_finances_compared(report, sheets, lang)]
    body = []
    for most in _LISTED:
        match section:
            case "risk":
                body = _risk(report, lang)
            case "finances":
                body = _finances(results["anaf_financials"], lang)
            case "tax":
                body = _tax(report, lang)
            case "courts":
                body = _courts(results["courts"], lang, most)
            case "suing":
                body = _suing(results["courts"], lang, most)
            case "contracts":
                body = _contracts(report, lang, most)
            case "people":
                body = _people(results["registry"], lang, most)
            case "sources":
                body = _sources(report, lang)
            case _:
                raise ValueError(f"unknown section: {section}")
        body = [*report_company_lines(report), "", *body, "", closing_line(report, lang)]
        if visible_length("\n".join(body)) <= MESSAGE_LIMIT:
            break
    return body


def keyboard(
    report: Report, lang: Lang, watched: bool, opened: str = "brief", chosen: bool = False
) -> InlineKeyboardMarkup:
    """The buttons under a message with this report."""
    around = []
    if base_section(opened) == "finances":
        sheets = next(result for result in report.results if result.source == "anaf_financials")
        found = periods(sheets) if sheets.older else []
        index = _period_index(opened, found)
        opened = _period_section(index)
        # The older period on the left.
        if index + 1 < len(found):
            around.append((f"◀ {_years(found[index + 1])}", _period_section(index + 1)))
        if index:
            around.append((f"{_years(found[index - 1])} ▶", _period_section(index - 1)))
    cui, offered = report.company.cui, _offered(report)
    return report_keyboard(cui, lang, watched, stamp(report), opened, offered, chosen, around)


def _period_section(index: int) -> str:
    """The section of the period of this index, the newest having 0."""
    return f"finances{index + 1}" if index else "finances"


def _period_index(section: str, found: list[tuple[int, int]]) -> int:
    """Which period the section is of. The newest if the report does not have it, as a newer report may not."""
    index = int(section.removeprefix("finances") or 1) - 1
    return index if index < len(found) else 0


def _years(period: tuple[int, int]) -> str:
    first, last = period
    return str(first) if first == last else f"{first}–{last}"


def _offered(report: Report) -> list[str]:
    """The sections that have something to say, if only why something is not known."""
    results = {result.source: result for result in report.results}
    courts, people = results["courts"], results["registry"].representatives
    empty = set()
    if (seen := courts.overview) and courts.status != "failed" and not courts.partial:
        if not seen.total:
            empty.add("courts")
        # None: the report is from before the list of creditors, which the section says.
        nobody = not seen.suing and seen.creditors == []
        if nobody and not (
            seen.suing_unnamed or seen.suing_left_out or seen.creditors_unnamed or seen.creditors_left_out
        ):
            empty.add("suing")
    # A report from before one of these says that it lacks it.
    won = [report.result(source) for source in (*AWARD_TITLES, "eu_funds")]
    if all(result and result.status == "not_found" and not result.partial for result in won):
        empty.add("contracts")
    if people and people.status == "ok" and not people.people and results["registry"].status != "failed":
        empty.add("people")
    return [section for section in SECTIONS if section not in empty]


# --- The report ---


def _source_line(result: SourceResult, lang: Lang) -> str:
    return source_line(result.source, status_of(result), lang)


def _unchecked_years(report: Report, result: SourceResult, lang: Lang, after: int = 0) -> list[str]:
    """That a balance sheet could not be checked, of a year later than `after`."""
    if not result.partial or result.status == "failed":
        return []
    there = {fact.as_of.year for fact in result.facts if fact.as_of}
    asked = checked_balance_years(report.created_at.astimezone(BUCHAREST).date())
    # A year without figures may also have no balance sheet: only when there is a single one is it known to have failed.
    years = [year for year in asked if year not in there]
    if after and max(years, default=0) <= after:
        return []
    key = "years.some" if not years else "years.one" if len(years) == 1 else "years.many"
    return [f"⚠️ {TEXTS[lang][key].format(years=', '.join(map(str, years)))}"]


def _gaps(report: Report, results: dict[str, SourceResult], lang: Lang) -> list[str]:
    """What was not checked, or not in full, by name."""
    texts = TEXTS[lang]
    failed = [texts[f"source.{result.source}"] for result in report.results if result.status == "failed"]
    partial = [texts[f"source.{r.source}"] for r in report.results if r.partial and r.status != "failed"]
    people = results["registry"].representatives
    if people and people.status in ("failed", "not_imported"):
        failed.append(texts["gaps.people"])
    missing = [texts[f"source.{s}"] for s in FLAG_SOURCES if s not in results and s not in report.pending]
    named = (("gaps.failed", failed), ("gaps.partial", partial), ("gaps.missing", missing))
    return [f"⚠️ {texts[key].format(sources=', '.join(sources))}" for key, sources in named if sources]


def _key_figures(report: Report, result: SourceResult, lang: Lang) -> list[str]:
    """The newest revenue, profit or loss, equity and debt, each with its change from the year before."""
    texts = TEXTS[lang]
    if result.status == "not_found":
        return [f"📊 {result_line(report, result, lang)}"]
    values = figures_by_year(result)
    keys = ("net_revenue", "net_profit", "net_loss", "total_equity", "total_debt")
    years = [year for key in keys for year in values.get(key, {})]
    if not years:
        return []
    year = max(years)
    now, before = ({key: values.get(key, {}).get(y) for key in keys} for y in (year, year - 1))
    outcome, other = ("net_loss", "net_profit") if now["net_loss"] else ("net_profit", "net_loss")
    if now[outcome] is None:
        outcome = other

    lines, compared = [], False
    for key in ("net_revenue", outcome, "total_equity", "total_debt"):
        if now[key] is None:
            continue
        label = texts["key.net_revenue" if key == "net_revenue" else f"fact.{key}"]
        limit = _REVENUE_DROP if key == "net_revenue" else None
        change = percent_change(before[key], now[key], lang, limit)
        if key == outcome and now[key] and before[other]:
            change = texts["key.loss_before" if key == "net_profit" else "key.profit_before"].format(year=year - 1)
        compared |= change is not None
        change = f" · {html.escape(change, quote=False)}" if change else ""
        lines.append(f"{label}: {lei(now[key], lang)}{change}")
    title = texts["key.compared" if compared else "key.year"].format(year=year, before=year - 1)
    return [heading("📊", title), *lines, *_unchecked_years(report, result, lang, after=year)]


def _case_counts(result: SourceResult, lang: Lang) -> list[str]:
    texts = TEXTS[lang]
    values = {fact.key: fact.value for fact in result.facts}
    if result.status == "failed" or "case_count" not in values:
        return []
    since = format_date(date.fromisoformat(str(values["searched_from"])), lang)
    matched = texts["key.matched"].format(date=since)
    lines = [f"⚖️ <b>{texts['key.cases']}:</b> {values['case_count']} ({matched})"]
    if (overview := result.overview) and overview.total:
        lines.append(f"{texts['key.against']}: {overview.against} · {texts['key.started']}: {overview.started}")
    if result.partial:
        lines.append(texts["chat.partial"])
    return lines


def _contract_count(result: SourceResult | None, lang: Lang) -> list[str]:
    """How many public contracts there are. Never what they are worth: the values cannot be added up."""
    if not result or not (awards := result.awards) or not awards.total:
        return []
    texts = TEXTS[lang]
    about = [texts["key.published"].format(quarter=format_quarter(awards.since, lang))]
    if awards.frameworks:
        about.append(texts["key.frameworks"].format(count=awards.frameworks))
    line = f"🏗 <b>{texts['key.contracts']}:</b> {awards.total} ({', '.join(about)})"
    return [line, *([texts["chat.partial"]] if result.partial else [])]


def _summary(report: Report, lang: Lang, room: int) -> list[str]:
    """The sentences in a block that opens with a tap, as many as fit in `room`."""
    if not report.sentences:
        return []
    texts = TEXTS[lang]
    title, rest = heading("📝", texts["report.summary"]), texts["chat.pdf_rest"]
    room -= visible_length(title) + len(rest) + 2
    lines = []
    for sentence in summary_texts(report):
        line = f"• {safe(sentence)}"
        room -= visible_length(line) + 1
        if room < 0:
            lines.append(rest)
            break
        lines.append(line)
    # Telegram folds a block of more than three lines, and shows a shorter one whole.
    return [title, f"<blockquote expandable>{'\n'.join(lines)}</blockquote>"]


def _brief(report: Report, results: dict[str, SourceResult], lang: Lang) -> list[str]:
    texts = TEXTS[lang]
    gaps = _gaps(report, results, lang)
    old = [f"⚠️ {note}" for note in result_notes(report, results["registry"], lang)]
    flags = [f"{FLAG_MARKS[flag.severity]} {texts[f'flag.{flag.code}.title']}" for flag in report.flags]
    pending = [f"⏳ {texts[f'report.pending.{source}']}" for source in report.pending]
    # While a source is still being checked, there is no saying that there are no flags.
    if not flags and not pending:
        # A tick would read as all clear beside a level that is not low, or one with signs.
        clear = report.risk is None or (report.risk.level == "low" and not report.risk.points)
        mark, none = ("⚠️", "report.no_flags.gaps") if gaps else ("✅" if clear else "ℹ️", "report.no_flags")
        flags = [f"{mark} {texts['report.flags']}: {texts[none]}"]
    level = risk_line(report, lang)
    blocks = [
        [*report_company_lines(report), *([level] if level else [])],
        [*flags, *pending, *gaps, *old],
        _key_figures(report, results["anaf_financials"], lang),
        _case_counts(results["courts"], lang) if "courts" in results else [],
        _contract_count(report.result("contracts"), lang),
    ]
    end = closing_line(report, lang)
    lines = [line for block in blocks if block for line in [*block, ""]]
    summary = _summary(report, lang, MESSAGE_LIMIT - visible_length("\n".join([*lines, "", end])))
    return [*lines, *summary, *([""] if summary else []), end]


# --- The sections ---


def _origin(found: Sequence[Page], lang: Lang, dated: bool = False) -> list[str]:
    """Where something is from, in one line: a link, or one for each year, and the dates.

    `dated`: the date of the data is always given, as for a file. Otherwise not if it is the day of retrieval.
    """
    if not found:
        return []
    texts = TEXTS[lang]
    first = found[0]
    host = html.escape(urlsplit(first.url).netloc)
    if len(found) == 1:
        links = f'<a href="{html.escape(first.url)}">{host}</a>'
    else:
        names = [str(page.as_of.year) if page.as_of else str(number) for number, page in enumerate(found, 1)]
        links = " · ".join(
            f'<a href="{html.escape(page.url)}">{name}</a>' for name, page in zip(names, found, strict=True)
        )
        links = f"{host}: {links}"
    parts = [links]
    if first.retrieved_at:
        parts.append(texts["report.retrieved"].format(date=day(first.retrieved_at, lang)))
    # The date of the data, if it has a single one that the link does not say.
    retrieved_on = first.retrieved_at.astimezone(BUCHAREST).date() if first.retrieved_at else None
    single = len(found) == 1 and len({fact.as_of for fact in first.facts}) <= 1
    if single and first.as_of and (dated or first.as_of != retrieved_on):
        parts.append(texts["report.file_date"].format(date=format_date(first.as_of, lang)))
    return [f"🔗 {' · '.join(parts)}"]


def _court_origin(result: SourceResult, lang: Lang) -> list[str]:
    return [" ".join(source_notes("courts", lang)), *_origin(pages(result), lang)]


def _row(label: str, cells: Sequence[str | None], indent: bool = False) -> str:
    """A row of the table. The newest year is bold, and the same words for every year are said once."""
    texts = [html.escape(cell or "–", quote=False) for cell in cells]
    if len(texts) > 1 and len(set(texts)) == 1 and texts[0][0].isalpha():
        values = f'<td colspan="{len(texts)}" align="right"><b>{texts[0]}</b></td>'
    else:
        texts[-1] = f"<b>{texts[-1]}</b>"
        values = "".join(f'<td align="right">{text}</td>' for text in texts)
    return f"<tr><td>{'• ' if indent else ''}{html.escape(label, quote=False)}</td>{values}</tr>"


def _figures(result: SourceResult, lang: Lang) -> str:
    """The balance sheets as a table, with a column for each year."""
    texts = TEXTS[lang]
    values = {**figures_by_year(result), "net_result": net_results(result)}
    sheets = balance(result, lang)

    def row(key: str, indent: bool = False) -> list[str]:
        amounts = [values.get(key, {}).get(year) for year in sheets.years]
        # No revenue and no result are worth knowing. Of the rest, what is zero in every year only takes room.
        if not any(amounts) and (key not in _ALWAYS_SHOWN or all(amount is None for amount in amounts)):
            return []
        cells = [None if amount is None else signed_amount(amount, lang) for amount in amounts]
        return [_row(texts[f"finances.{key}"], cells, indent)]

    part = bool(row("current_assets"))
    # The chat has room for a word where the PDF has a sentence.
    words = {texts[f"ratio.{key}"]: texts[f"finances.{key}"] for key in ("negative_equity", "zero_equity", "no_debt")}
    ratios = []
    by_label = dict(sheets.ratios)
    for key in ("debt_to_equity", "assets_to_debt"):
        shown = [words.get(text, text) if text else None for text in by_label.get(texts[f"ratio.{key}"], [])]
        if any(text and text.strip("0.,x") for text in shown):
            ratios.append(_row(texts[f"finances.{key}"], shown))
    groups = {
        "results": [*row("net_revenue"), *row("total_income"), *row("total_expenses"), *row("net_result")],
        "owns": [
            *row("fixed_assets"),
            *row("current_assets"),
            *row("inventories", part),
            *row("receivables", part),
            *row("cash", part),
        ],
        "financed": [*row("total_equity"), *row("total_debt")],
        "other": [*ratios, *row("employees")],
    }
    if not any(groups[title] for title in ("results", "owns", "financed")) and not row("employees"):
        return f"<p>{texts['finances.zeros']}</p>"
    years = "".join(f'<th align="right">{year}</th>' for year in sheets.years)
    lines = [f'<tr><th align="left">{texts["finances.unit"]}</th>{years}</tr>']
    for title, found in groups.items():
        if found:
            span = len(sheets.years) + 1
            lines += [f'<tr><th colspan="{span}" align="left">{texts[f"finances.{title}"]}</th></tr>', *found]
    return f"<table bordered striped compact>\n{'\n'.join(lines)}\n</table>"


def _by_hand(lang: Lang) -> list[list[str]]:
    """What the user must look up, with the address of each: the tax debts, and the pledges."""
    texts = TEXTS[lang]

    def link(url: str) -> str:
        return f'<a href="{url}">{url.removeprefix("https://").removeprefix("www.").rstrip("/")}</a>'

    return [
        [heading("🏛", texts["details.taxes"]), texts["tax.note"], link(TAX_DEBTS_URL)],
        [heading("🔒", texts["details.pledges"]), texts["pledges.note"], link(RNPM_URL)],
    ]


def _missing_runs(years: Sequence[int], lang: Lang) -> list[str]:
    """That these years, in order, could not be checked: a line for each run of years that follow each other."""
    return [f"⚠️ {text}" for text in missing_runs(years, lang)]


def _period_notes(
    report: Report, result: SourceResult, found: list[tuple[int, int]], index: int, lang: Lang
) -> list[str]:
    """What the period lacks: the years that could not be checked, and those without a balance sheet.

    A period answers for more than its own years: for those down to the period before it, and the newest and the
    oldest for all that are newer or older. So no year that could not be checked goes unsaid.
    """
    first, last = found[index]
    floor = found[index + 1][1] + 1 if index + 1 < len(found) else result.older.since
    ceiling = last if index else report.created_at.year
    there = {fact.as_of.year for fact in [*result.facts, *result.older.facts] if fact.value is not None and fact.as_of}
    asked = checked_balance_years(report.created_at.astimezone(BUCHAREST).date())
    unknown = [year for year in asked if year not in there] if result.partial or result.status == "failed" else []
    notes = []
    if any(floor <= year <= ceiling for year in asked):
        notes += _missing_runs(asked, lang) if result.status == "failed" else _unchecked_years(report, result, lang)
    missing = [year for year in result.older.missing if floor <= year <= ceiling]
    # None of the imported years that are missing was checked, so each is named.
    notes += _missing_runs(missing, lang)
    if none := [year for year in range(first, last + 1) if year not in {*there, *missing, *unknown}]:
        notes.append(TEXTS[lang]["finances.no_sheet"].format(years=", ".join(map(str, none))))
    return notes


def _period_table(report: Report, result: SourceResult, found: list[tuple[int, int]], index: int, lang: Lang) -> Rich:
    first, last = found[index]
    facts = [fact for fact in [*result.older.facts, *result.facts] if fact.as_of and first <= fact.as_of.year <= last]
    shown = result.model_copy(update={"facts": sorted(facts, key=lambda fact: fact.as_of)})
    title = f"{TEXTS[lang]['section.finances']} · {_years(found[index])}"
    notes = _period_notes(report, result, found, index, lang)
    return _finances_table(report, shown, lang, title, notes, newest=index == 0)


def _industry(report: Report, lang: Lang) -> list[str]:
    """The comparison with the industry: a line, a table and what it means, or the one sentence."""
    if (found := industry_table(report, lang, clean=lambda name: inert(name[:_NAME_OF_ACTIVITY]))) is None:
        return []

    def paragraph(lines: Sequence[str]) -> str:
        return f"<p>{'<br>'.join(html.escape(line, quote=False) for line in lines)}</p>"

    if not found.rows:
        return [paragraph(found.notes)]

    def row(cells: Sequence[str], tag: str) -> str:
        sides = ("left", "right", "right", "left")
        return "".join(
            f'<{tag} align="{side}">{html.escape(cell, quote=False)}</{tag}>'
            for side, cell in zip(sides, cells, strict=True)
        )

    lines = [f"<tr>{row(found.header, 'th')}</tr>", *(f"<tr>{row(cells, 'td')}</tr>" for cells in found.rows)]
    table = f"<table bordered striped compact>\n{'\n'.join(lines)}\n</table>"
    return [paragraph([found.intro]), table, paragraph(found.notes)]


def _finances_table(
    report: Report,
    result: SourceResult,
    lang: Lang,
    title: str = "",
    notes: list[str] | None = None,
    newest: bool = True,
) -> Rich:
    """The whole message, because a table can only be in a rich one."""
    title = title or TEXTS[lang]["section.finances"]
    notes = _unchecked_years(report, result, lang) if notes is None else notes
    # The imported years and ANAF's are from different sites, and each has its own line.
    hosts: dict[str, list[Page]] = {}
    for page in pages(result):
        hosts.setdefault(urlsplit(page.url).netloc, []).append(page)
    origin = [line for found in hosts.values() for line in _origin(found, lang)]

    def paragraph(lines: Sequence[str]) -> str:
        return f"<p>{'<br>'.join(lines)}</p>"

    return Rich(
        "\n".join(
            [
                paragraph(report_company_lines(report)),
                paragraph([heading("📊", title), *notes]),
                _figures(result, lang),
                *(_industry(report, lang) if newest else []),
                *map(paragraph, _by_hand(lang)),
                paragraph(origin),
                paragraph([closing_line(report, lang)]),
            ]
        )
    )


def _risk(report: Report, lang: Lang) -> list[str]:
    section = risk_section(report, lang)
    # The bot's own words and figures, so nothing to make inert.
    lines = [html.escape(line.text, quote=False) for line in section.lines]
    if level := risk_line(report, lang):
        lines = [level, *(f"• {line}" for line in lines[1:])]
    return [heading("📉", section.title), *lines, *(line for note in section.notes for line in ("", note))]


def _finances(result: SourceResult, lang: Lang) -> list[str]:
    """The section when there is no balance sheet to show."""
    origin = _origin(pages(result), lang)
    return [
        heading("📊", TEXTS[lang]["section.finances"]),
        _source_line(result, lang),
        *_missing_runs(result.older.missing if result.older else [], lang),
        *(line for block in _by_hand(lang) for line in ("", *block)),
        *(["", *origin] if origin else []),
    ]


def _finances_compared(report: Report, result: SourceResult, lang: Lang) -> Rich:
    """The section without a table of figures, but with the comparison: a rich message, which can have its table."""

    def paragraphs(lines: Sequence[str]) -> list[str]:
        return [f"<p>{block.replace(chr(10), '<br>')}</p>" for block in "\n".join(lines).split("\n\n")]

    lines = _finances(result, lang)
    # The first empty line ends what is said about the figures.
    about = lines.index("")
    return Rich(
        "\n".join(
            [
                *paragraphs(report_company_lines(report)),
                *paragraphs(lines[:about]),
                *_industry(report, lang),
                *paragraphs(lines[about + 1 :]),
                *paragraphs([closing_line(report, lang)]),
            ]
        )
    )


def _tax(report: Report, lang: Lang) -> list[str]:
    section = tax_section(report, lang)
    origin = [line for page in section.pages for line in _origin([page], lang)]
    return [
        heading("🏛", section.title),
        *(safe(line.text, _ENTRY_LIMIT) for line in section.lines),
        *(["", *section.notes] if section.notes else []),
        *(["", *origin] if origin else []),
    ]


def _partial(result: SourceResult, lang: Lang) -> list[str]:
    return [f"⚠️ {TEXTS[lang]['chat.partial']}"] if result.partial else []


def _without_overview(title: str, result: SourceResult, lang: Lang) -> list[str]:
    """A section for courts that were not checked, or were before the overview existed."""
    old = result.status == "ok"
    said = TEXTS[lang]["details.not_in_report.many"] if old else _source_line(result, lang)
    return [title, said, *(["", *_court_origin(result, lang)] if old else [])]


def _courts(result: SourceResult, lang: Lang, most: int) -> list[str]:
    texts = TEXTS[lang]
    title = heading("⚖️", texts["section.courts"])
    if not (overview := result.overview):
        return _without_overview(title, result, lang)
    since = next(fact.value for fact in result.facts if fact.key == "searched_from")
    lines = [
        title,
        f"{texts['fact.case_count']}: {overview.total}",
        f"{texts['fact.searched_from']}: {format_date(date.fromisoformat(str(since)), lang)}",
        *_partial(result, lang),
        "",
    ]
    for group in COURT_GROUPS:
        count = getattr(overview, group)
        # That there are none of the first three is worth saying.
        if count or group in ("started", "against", "own_insolvency"):
            lines.append(f"{texts[f'overview.{group}']}: {count}")
    if overview.categories:
        lines += ["", f"<b>{texts['overview.categories']}</b>"]
        for name, cases in overview.categories[:most]:
            lines.append(f"{safe(name or texts['overview.no_category'], _ENTRY_LIMIT)}: {cases}")
        if len(overview.categories) > most:
            lines.append(texts["chat.pdf_rest"])
    return [*lines, "", texts["details.overview_note"], "", *_court_origin(result, lang)]


def _entries(lines: Sequence[Line], limit: int = _ENTRY_LIMIT, after: Sequence[str] = ()) -> list[str]:
    """The lines of a section with names, those about what is missing, and what is said `after` them.

    Each name stands out, in bold and with a number if there are several, and has an empty line around its entry.
    """
    several = sum(bool(line.name) for line in lines) > 1
    shown: list[str] = []
    number = 0
    for position, line in enumerate(lines):
        if line.name:
            number += 1
            text = safe(line.text, _ENTRY_LIMIT)
            text = f'<a href="{html.escape(line.url)}">{text}</a>' if line.url else text
            entry = f"{f'{number}. ' if several else ''}<b>{safe(line.name, limit)}</b>\n{text}"
        else:
            entry = f"{'⚠️ ' if line.warning else ''}{safe(f'{line.text[0].upper()}{line.text[1:]}')}"
        # What stands right before the first name is about the list.
        followed = position + 1 < len(lines) and bool(lines[position + 1].name)
        title = followed and not (line.name or line.warning or number)
        if shown and (line.name or title or lines[position - 1].name):
            shown.append("")
        shown.append(f"<b>{entry}</b>" if title else entry)
    if after and lines and lines[-1].name:
        shown.append("")
    return [*shown, *after]


def _in_pdf(parties: Sequence[CourtParty], more: int, most: int, lang: Lang) -> list[str]:
    if len(parties) <= most:
        return []
    return [TEXTS[lang]["chat.pdf_first"].format(count=len(parties)) if more else TEXTS[lang]["chat.pdf_all"]]


def _suing(result: SourceResult, lang: Lang, most: int) -> list[str]:
    """Who sues the company, and the creditors in its own insolvency."""
    texts = TEXTS[lang]
    title = heading("👤", texts["section.suing"])
    if not (overview := result.overview):
        return _without_overview(title, result, lang)
    # What the other views say of parties does not answer "who".
    nobody = []
    if overview.creditors is not None and not (overview.suing or overview.suing_unnamed or overview.suing_left_out):
        key = "chat.nobody_else" if overview.creditors else "chat.nobody"
        nobody = [texts[f"{key}.gaps" if result.partial else key]]
    lines = [
        title,
        texts["chat.no_proof"],
        *_partial(result, lang),
        "",
        *(
            nobody
            or _entries(
                suing_section(result, lang, most).lines,
                after=_in_pdf(overview.suing, overview.suing_more, most, lang),
            )
        ),
    ]
    if creditors := creditors_section(result, lang, most):
        lines += [
            "",
            heading("🏦", creditors.title),
            texts["details.creditors_note"],
            "",
            *_entries(creditors.lines, after=_in_pdf(overview.creditors or [], overview.creditors_more, most, lang)),
        ]
    notes = f"{texts['chat.same_name']} {texts['details.appeal_note']}"
    return [*lines, "", notes, "", *_court_origin(result, lang)]


def _contracts(report: Report, lang: Lang, most: int) -> list[str]:
    """The public contracts, the EU tenders and the EU-funded projects. A contract can be in the first two."""

    def in_pdf(listed: int, everything: bool) -> list[str]:
        if listed <= most:
            return []
        return [TEXTS[lang]["chat.pdf_all"] if everything else TEXTS[lang]["chat.pdf_newest"].format(count=listed)]

    parts = []
    for icon, source in zip(("🏗", "🇪🇺"), AWARD_TITLES, strict=True):
        result = report.result(source)
        awards = result.awards if result else None
        listed = len(awards.newest) if awards else 0
        rest = in_pdf(listed, bool(awards) and awards.total == listed and not awards.more)
        parts.append((icon, awards_section(report, source, lang, most), rest))
    result = report.result("eu_funds")
    projects = result.projects if result else None
    listed = len(projects.newest) if projects else 0
    rest = in_pdf(listed, bool(projects) and projects.total == listed)
    parts.append(("💶", projects_section(report, lang, most), rest))

    lines = []
    for icon, section, rest in parts:
        origin = _origin(section.pages, lang)
        lines += [
            *([""] if lines else []),
            heading(icon, section.title),
            *_entries(section.lines, _ENTRY_LIMIT if most > 1 else _SHORT_LIMIT, rest),
            *(["", " ".join(section.notes)] if section.notes else []),
            *(["", *origin] if origin else []),
        ]
    return lines


def _people(result: SourceResult, lang: Lang, most: int) -> list[str]:
    section = people_section(result, lang)
    if result.status == "failed" and result.representatives is None:
        return [heading("👥", section.title), TEXTS[lang]["people.failed"]]
    named = [line for line in section.lines if line.name]
    rest = [TEXTS[lang]["chat.pdf_rest"]] if len(named) > most else []
    lines = [*_entries(named[:most], after=rest), *_entries([line for line in section.lines if not line.name])]
    # The line about the source has the date of the file.
    origin, known = _origin(section.pages, lang, dated=True), result.representatives
    partial = [TEXTS[lang]["people.partial"]] if known and known.status == "partial" else []
    notes = [*partial, *origin] if origin else section.notes
    return [heading("👥", section.title), *lines, *(["", *notes] if notes else [])]


def _sources(report: Report, lang: Lang) -> list[str]:
    texts = TEXTS[lang]
    lines = [heading("🔗", texts["report.sources"])]
    for result in report.results:
        name, status = result_status(report, result, lang)
        mark = "⚠️ " if result.partial or result.status == "failed" else ""
        lines += ["", f"{mark}<b>{name}:</b> {status}"]
        if result.source in ("registry", "tenders"):
            lines += [f"⚠️ {note}" for note in result_notes(report, result, lang)]
        elif result.status != "failed" and (notes := result_notes(report, result, lang)):
            lines.append(" ".join(notes))
        lines += project_dates(result, lang)
        lines += [f"⚠️ {text}" for text in [*missing_quarters(result, lang), *project_gaps(result, lang)]]
        lines += _origin(pages(result), lang, dated=result.source == "registry")
        lines += _missing_runs(result.older.missing if result.older else [], lang)
        lines += _origin(imported_pages(result), lang)
    for name, text in not_in_report(report, lang):
        lines += ["", f"<b>{name}:</b> {text}"]
    return lines
