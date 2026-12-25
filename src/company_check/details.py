"""The details of a report, for the bot, the command line and the PDF: figures, ratios, court overview and people.

They hold names from the sources, so nothing here is for Claude or for a log.
"""

from collections.abc import Callable, Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal, NamedTuple

from company_check.models import (
    Award,
    Awards,
    CourtOverview,
    Industry,
    Measure,
    Project,
    Reason,
    Report,
    Risk,
    SourceResult,
)
from company_check.presentation import (
    Page,
    missing_quarters,
    not_in_report,
    pages,
    project_dates,
    project_gaps,
    result_line,
    result_notes,
    source_line,
    source_notes,
    status_of,
    value_text,
)
from company_check.texts import (
    TEXTS,
    Lang,
    fold,
    format_amount,
    format_date,
    format_quarter,
    lei,
    localized,
    percent_change,
)

# ANAF's list of companies with tax debts. A CAPTCHA protects it, so it can only be linked.
TAX_DEBTS_URL = "https://www.anaf.ro/restante/"
# The register of security over movable assets. It too can only be linked, because of a CAPTCHA.
RNPM_URL = "https://mj.rnpm.ro/"
FIGURES = (
    "net_revenue",
    "total_income",
    "total_expenses",
    "net_profit",
    "net_loss",
    "fixed_assets",
    "current_assets",
    "inventories",
    "receivables",
    "cash",
    "total_equity",
    "total_debt",
    "employees",
)
# What ANAF says of the company's taxes, in the order it is shown.
_TAX_FACTS = (
    "registration_status",
    "vat_payer",
    "vat_since",
    "vat_cash",
    "vat_split",
    "e_invoice",
    "inactive",
    "inactive_since",
    "reactivated_on",
    "deregistered_on",
)
# The sources of the section about public contracts, and the title of each part. The EU-funded projects come after.
AWARD_TITLES = {"contracts": "section.contracts", "tenders": "details.tenders"}
COURT_GROUPS = ("started", "against", "own_insolvency", "creditor", "criminal", "other")
# How many of the suing parties, and of the creditors, the command line lists. The PDF lists all that the report has.
_LISTED_PARTIES = 10
# The mark of a flag, by its severity.
FLAG_MARKS = {"serious": "🔴", "warning": "🟠", "info": "🔵"}
# A level is never marked as good.
_RISK_MARKS = {"high": "🔴", "medium": "🟠", "low": "⚪", "unknown": "⚪", "state": "🔴"}
_RISK_NOTES = ("small_debt", "state_unchecked")
# The roles in the registry file, in lowercase and without diacritics. Others are shown as they are.
_ROLES = {
    "administrator": "administrator",
    "reprezentant al persoanei juridice": "representative of the legal entity",
    "lichidator judiciar": "judicial liquidator",
    "lichidator": "liquidator",
    "lichidator provizoriu": "provisional liquidator",
    "lichidator judiciar provizoriu": "provisional judicial liquidator",
    "administrator si reprezentant": "administrator and representative",
    "administrator si conducator": "administrator and manager",
    "administrator judiciar": "judicial administrator",
    "administrator judiciar provizoriu": "provisional judicial administrator",
    "administrator special": "special administrator",
    "administrator provizoriu": "provisional administrator",
    "administrator concordatar": "administrator of an arrangement with creditors",
    "administrator repus in functie": "reinstated administrator",
    "reprezentant administrator persoana juridica": "representative of an administrator that is a legal entity",
    "reprezentant legal": "legal representative",
    "director general unic": "sole general director",
    "membru in consiliul de supraveghere": "member of the supervisory board",
    "membru in directorat": "member of the management board",
    "mandatar": "authorized agent",
}


class Line(NamedTuple):
    text: str
    # A name from a source, which the text is about.
    name: str = ""
    # The page that the text is about.
    url: str = ""
    # Something is missing.
    warning: bool = False


class Section(NamedTuple):
    title: str
    lines: list[Line]
    notes: list[str]
    # Where it is from.
    pages: list[Page]


class IndustryTable(NamedTuple):
    """The comparison with the industry. Without rows, `notes` is the one sentence that says why."""

    intro: str
    header: list[str]
    rows: list[list[str]]
    notes: list[str]


class Balance(NamedTuple):
    """The balance sheets as rows of texts, each with one text for every year. None: there is no such figure."""

    years: list[int]
    figures: list[tuple[str, list[str | None]]]
    ratios: list[tuple[str, list[str | None]]]


def _ratio(part: int, whole: int, lang: Lang) -> str:
    value = Decimal(part) / Decimal(whole)
    if 0 < value < Decimal("0.005"):
        text = "<0.01x"
    else:
        text = f"{value.quantize(Decimal('0.01'), ROUND_HALF_UP):,}x"
    return localized(text, lang)


def figures_by_year(result: SourceResult) -> dict[str, dict[int, int]]:
    """The figures of the balance sheets by key and year."""
    values: dict[str, dict[int, int]] = {}
    for fact in result.facts:
        if fact.value is not None and fact.as_of:
            values.setdefault(fact.key, {})[fact.as_of.year] = fact.value
    # A year has a profit and a loss, and the one that did not happen is 0 and says nothing.
    for one, other in (("net_profit", "net_loss"), ("net_loss", "net_profit")):
        if not any(values.get(one, {}).values()) and any(values.get(other, {}).values()):
            values.pop(one, None)
    return values


def net_results(result: SourceResult) -> dict[int, int]:
    """The profit of each year, negative for a loss."""
    found: dict[int, dict[str, int]] = {}
    for fact in result.facts:
        if fact.key in ("net_profit", "net_loss") and fact.value is not None and fact.as_of:
            found.setdefault(fact.as_of.year, {})[fact.key] = fact.value
    # Of a year with only a zero for one of them, it is not known whether there was the other.
    return {
        year: values.get("net_profit", 0) - values.get("net_loss", 0)
        for year, values in found.items()
        if len(values) == 2 or any(values.values())
    }


def balance(result: SourceResult, lang: Lang) -> Balance:
    texts = TEXTS[lang]
    values = figures_by_year(result)
    years = sorted({fact.as_of.year for fact in result.facts if fact.value is not None and fact.as_of})

    def ratio(part: str, whole: str, without: Callable[[int], str]) -> list[str | None]:
        row = []
        for year in years:
            above, below = values.get(part, {}).get(year), values.get(whole, {}).get(year)
            if above is None or below is None:
                row.append(None)
            else:
                row.append(_ratio(above, below, lang) if below > 0 else texts[without(below)])
        return row

    figures = [
        (texts[f"fact.{key}"], [format_amount(values[key][y], lang) if y in values[key] else None for y in years])
        for key in FIGURES
        if key in values
    ]
    ratios = [
        (
            texts["ratio.debt_to_equity"],
            ratio("total_debt", "total_equity", lambda equity: f"ratio.{'negative' if equity < 0 else 'zero'}_equity"),
        ),
        (texts["ratio.assets_to_debt"], ratio("current_assets", "total_debt", lambda debt: "ratio.no_debt")),
    ]
    return Balance(years, figures, [row for row in ratios if any(row[1])])


def periods(result: SourceResult) -> list[tuple[int, int]]:
    """The first and last year of each period of three years with balance sheets, the newest first.

    They are counted back from the newest year with figures. The oldest starts at the oldest year with figures.
    """
    facts = [*result.facts, *(result.older.facts if result.older else [])]
    years = {fact.as_of.year for fact in facts if fact.value is not None and fact.as_of}
    if not years:
        return []
    newest, oldest = max(years), min(years)
    lasts = sorted({newest - (newest - year) // 3 * 3 for year in years}, reverse=True)
    return [(max(last - 2, oldest), last) for last in lasts]


def _by_year(years: list[int], rows: list[tuple[str, list[str | None]]]) -> list[Line]:
    return [
        Line(f"{label}: {', '.join(f'{text} ({year})' for year, text in zip(years, row, strict=True) if text)}")
        for label, row in rows
    ]


def _fact_lines(result: SourceResult, keys: Sequence[str], lang: Lang) -> list[Line]:
    """The facts of a source that the report has, and how the check of the source ended unless all is well."""
    status = status_of(result)
    ended = [] if status == "ok" else [Line(source_line(result.source, status, lang))]
    facts = {fact.key: fact for fact in result.facts if fact.value is not None}
    lines = [Line(f"{TEXTS[lang][f'fact.{key}']}: {value_text(facts[key], lang)}") for key in keys if key in facts]
    return [*ended, *lines]


def _sanction_lines(result: SourceResult, found: Sequence[str], lang: Lang) -> list[Line]:
    """What the comparison with the EU sanctions list `found`, and the references of the organisations."""
    texts, status = TEXTS[lang], status_of(result)
    lines = [] if status == "ok" else [source_line(result.source, status, lang)]
    lines += found
    if references := [str(fact.value) for fact in result.facts if fact.key == "reference"]:
        lines.append(f"{texts['fact.reference']}: {', '.join(references)}")
        more = next(fact.value for fact in result.facts if fact.key == "matches") - len(references)
        lines += [texts["awards.more"].format(count=more)] if more else []
    return [Line(line) for line in lines]


def tax_section(report: Report, lang: Lang) -> Section:
    """The company's status at ANAF, its VAT number in VIES, and its name on the EU sanctions list."""
    lines, notes, found = [], [], []
    for source, keys in (("anaf_company", _TAX_FACTS), ("vies", ("valid",)), ("sanctions", ())):
        lines += [Line(f"{name}: {text}") for name, text in not_in_report(report, lang, [source])]
        if (result := report.result(source)) is None:
            continue
        about = result_notes(report, result, lang)
        if source == "sanctions":
            lines += _sanction_lines(result, about[:1], lang)
            about = about[1:]
        else:
            lines += _fact_lines(result, keys, lang)
        notes += about
        found += pages(result)
    return Section(TEXTS[lang]["section.tax"], lines, notes, found)


def _overview_lines(result: SourceResult, overview: CourtOverview, lang: Lang) -> list[Line]:
    texts = TEXTS[lang]
    since = next((fact.value for fact in result.facts if fact.key == "searched_from"), None)
    lines = [f"{texts['fact.case_count']}: {overview.total}"]
    if since:
        lines.append(f"{texts['fact.searched_from']}: {format_date(date.fromisoformat(str(since)), lang)}")
    lines += [f"{texts[f'overview.{group}']}: {getattr(overview, group)}" for group in COURT_GROUPS]
    if overview.categories:
        counts = ", ".join(f"{name or texts['overview.no_category']} {cases}" for name, cases in overview.categories)
        lines.append(f"{texts['overview.categories']}: {counts}")
    return [Line(line) for line in lines]


def _courts_partial(result: SourceResult, lang: Lang) -> list[str]:
    return [TEXTS[lang]["details.courts_partial"]] if result.partial else []


def overview_section(result: SourceResult, lang: Lang) -> Section:
    texts = TEXTS[lang]
    notes = [*_courts_partial(result, lang), texts["details.overview_note"]]
    return Section(texts["details.overview"], _overview_lines(result, result.overview, lang), notes, pages(result))


def _parties_section(
    result: SourceResult, lang: Lang, kind: Literal["suing", "creditors"], most: int | None, none: str
) -> Section:
    """At most so many parties, then what the list lacks. `none` is the text for when there is nothing to list."""
    texts = TEXTS[lang]
    overview = result.overview
    parties = getattr(overview, kind) or []
    more, unnamed, left_out = (getattr(overview, f"{kind}_{count}") for count in ("more", "unnamed", "left_out"))
    lines = []
    for party in parties[:most]:
        text = texts["parties.cases"].format(count=party.cases)
        if party.latest:
            text += f", {texts['parties.latest'].format(date=format_date(party.latest, lang))}"
        lines.append(Line(text, party.name))
    more += len(parties) - len(lines)
    if not lines:
        lines.append(Line(texts["parties.unknown" if unnamed or left_out else none]))
    if more:
        lines.append(Line(texts["parties.more"].format(count=more)))
    if unnamed:
        lines.append(Line(texts[f"{kind}.unnamed"].format(count=unnamed)))
    if left_out:
        lines.append(Line(texts["parties.left_out"].format(count=left_out)))
    notes = [*_courts_partial(result, lang), texts[f"details.{kind}_note"], texts["details.appeal_note"]]
    return Section(texts[f"details.{kind}"], lines, notes, pages(result))


def suing_section(result: SourceResult, lang: Lang, most: int | None = None) -> Section:
    """Who sues the company, at most so many of them."""
    if result.overview.creditors is None:
        none = "details.not_in_report.many"
    elif result.overview.creditors:
        none = "suing.only_insolvency.gaps" if result.partial else "suing.only_insolvency"
    else:
        none = "report.no_flags.gaps" if result.partial else "report.no_flags"
    return _parties_section(result, lang, "suing", most, none)


def creditors_section(result: SourceResult, lang: Lang, most: int | None = None) -> Section | None:
    """The creditors in the company's own insolvency, at most so many of them. None: there is no such case."""
    if not result.overview.own_insolvency:
        return None
    # Every such case has a creditor or is counted as one without, so only an older report has nothing to say.
    return _parties_section(result, lang, "creditors", most, "details.not_in_report.people")


def _role(role: str, lang: Lang) -> str:
    return _ROLES.get(fold(role), role) if lang == "en" else role


def people_section(result: SourceResult, lang: Lang) -> Section:
    """The company's legal representatives, from the registry's file."""
    texts = TEXTS[lang]
    known = result.representatives
    if known is None:
        return Section(texts["details.people"], [Line(texts["details.not_in_report.people"])], [], [])
    lines = [Line(_role(person.role, lang), person.name) for person in known.people]
    if known.more:
        lines.append(Line(texts["people.more"].format(count=known.more)))
    if known.status in ("unavailable", "failed", "not_imported"):
        lines.append(Line(texts[f"people.{known.status}"]))
    elif known.status == "ok" and not lines:
        lines.append(Line(texts["people.none"]))
    notes = [texts["people.partial"]] if known.status == "partial" else []
    if known.file_date:
        notes.append(texts["people.file_date"].format(date=format_date(known.file_date, lang)))
    return Section(texts["details.people"], lines, notes, pages(result))


def _covered(result: SourceResult, awards: Awards, lang: Lang) -> list[Line]:
    """The quarters that were checked, and those that are missing."""
    texts = TEXTS[lang]
    first, last = format_quarter(awards.since, lang), format_quarter(awards.until, lang)
    covered = texts["contracts.quarter" if first == last else "contracts.quarters"].format(first=first, last=last)
    return [Line(covered), *(Line(text, warning=True) for text in missing_quarters(result, lang))]


def _award_line(award: Award, lang: Lang) -> Line:
    texts = TEXTS[lang]
    name = award.buyer or texts["awards.no_buyer"]
    signed = format_date(award.signed, lang) if award.signed else ""
    if award.kind == "notice":
        # The address is that of the English page.
        url = (award.url or "").replace("/en/", f"/{lang}/", 1)
        return Line(texts["awards.notice"].format(number=url.rpartition("/")[2], date=signed), name, url)
    kind = "" if award.kind == "contract" else texts[f"awards.{award.kind}"]
    value = texts["awards.no_value"] if award.value is None else lei(award.value, lang)
    return Line(" · ".join(filter(None, [signed, value, kind])), name)


def awards_section(report: Report, source: str, lang: Lang, most: int | None = None) -> Section:
    """What SEAP or TED has of the contracts the company won, with at most so many of the newest.

    No values are added up: the same one is repeated across lots, partners, framework agreements and their contracts.
    """
    texts = TEXTS[lang]
    title, result = texts[AWARD_TITLES[source]], report.result(source)
    if result is None:
        return Section(title, [Line(texts["details.not_in_report.many"])], [], [])
    if (awards := result.awards) is None:
        return Section(title, [Line(source_line(source, status_of(result), lang))], [], pages(result))

    def count(number: int) -> str:
        return texts["awards.at_least"].format(count=number) if awards.more else str(number)

    lines = []
    # What "none" means, and how to read what is listed.
    notes = [f"{source}.match_note"]
    if awards.total:
        overlap = ["tenders.overlap_note"] if source == "tenders" else []
        notes = [*overlap, f"{source}.values_note", *notes]
    if source == "contracts":
        lines += _covered(result, awards, lang)
    elif result.partial:
        lines.append(Line(texts["chat.partial"], warning=True))
    unmatched = []
    if awards.unmatched:
        unmatched = [Line(texts["tenders.unmatched"].format(count=awards.unmatched), warning=True)]
    if not awards.total:
        none = ".unmatched" if unmatched else ".gaps" if result.partial else ""
        lines += [Line(texts[f"{source}.none{none}"]), *unmatched]
    else:
        lines += [Line(texts[f"{source}.total"].format(count=count(awards.total))), *unmatched]
        if source == "contracts":
            for key in ("contracts", "frameworks", "call_offs", "buyers"):
                lines.append(Line(texts[f"contracts.{key}"].format(count=getattr(awards, key))))
        newest = awards.newest[:most]
        lines += [Line(texts["awards.newest"]), *(_award_line(award, lang) for award in newest)]
        if awards.total > len(newest):
            lines.append(Line(texts["awards.more"].format(count=count(awards.total - len(newest)))))
    return Section(title, lines, [texts[note] for note in notes], pages(result))


def _project_line(project: Project, lang: Lang) -> Line:
    texts = TEXTS[lang]
    parts = [
        texts.get(f"programme.{project.programme}", project.programme),
        texts.get(f"stage.{project.stage}", texts["stage.unknown"]),
        texts["funds.started"].format(date=format_date(project.started, lang)) if project.started else "",
        texts["awards.no_value"] if project.value is None else lei(project.value, lang),
    ]
    return Line(" · ".join(filter(None, parts)), project.title or texts["funds.no_title"])


def projects_section(report: Report, lang: Lang, most: int | None = None) -> Section:
    """The EU-funded projects under the company's name, with at most so many of the newest."""
    texts = TEXTS[lang]
    title, result = texts["details.eu_funds"], report.result("eu_funds")
    if result is None:
        return Section(title, [Line(texts["details.not_in_report.many"])], [], [])
    if (projects := result.projects) is None:
        return Section(title, [Line(source_line(result.source, status_of(result), lang))], [], pages(result))
    lines = [Line(text) for text in project_dates(result, lang)]
    lines += [Line(text, warning=True) for text in project_gaps(result, lang)]
    notes = [texts["funds.match_note"]]
    if projects.total:
        newest = projects.newest[:most]
        lines += [Line(texts["funds.total"].format(count=projects.total)), Line(texts["awards.newest"])]
        lines += [_project_line(project, lang) for project in newest]
        if projects.total > len(newest):
            lines.append(Line(texts["awards.more"].format(count=projects.total - len(newest))))
        notes.insert(0, texts["funds.values_note"])
    elif not projects.unclear and not projects.unlisted:
        lines.append(Line(texts["funds.none.gaps" if result.partial else "funds.none"]))
    return Section(title, lines, notes, pages(result))


def _state_names(risk: Risk, lang: Lang) -> str:
    return ", ".join(TEXTS[lang][f"flag.{reason.code}.title"] for reason in _signs(risk))


def _signs(risk: Risk) -> list[Reason]:
    """The reasons but for the notes: the signs, the states, or why there is no level."""
    return [reason for reason in risk.reasons if reason.code not in _RISK_NOTES]


def _level_text(risk: Risk, lang: Lang) -> str:
    texts = TEXTS[lang]
    if risk.level == "state":
        return f"{texts['risk.state_line']}: {_state_names(risk, lang)}"
    if risk.level == "unknown":
        return f"{texts['risk.line']}: {texts['risk.level.unknown']}"
    count = len(_signs(risk))
    key = "risk.signs.none" if not count else "risk.signs.one" if count == 1 else "risk.signs.many"
    line = f"{texts['risk.line']}: {texts[f'risk.level.{risk.level}']} · {texts[key].format(count=count)}"
    # They alone make the level low, whatever the signs.
    small = any(reason.code == "small_debt" for reason in risk.reasons)
    return f"{line} · {texts['risk.small_debts']}" if small else line


def risk_line(report: Report, lang: Lang, marked: bool = True) -> str | None:
    """The level in one line. None: the report has none. Without a mark for the PDF, whose font lacks them."""
    if (risk := report.risk) is None:
        return None
    mark = f"{_RISK_MARKS[risk.level]} " if marked else ""
    return f"{mark}{_level_text(risk, lang)}"


def _debt_share(debt: int, assets: int) -> int:
    """In whole percent, and never so rounded that it is not above the limit of 80."""
    return max((200 * debt + assets) // (2 * assets), 81)


def _sign_text(reason: Reason, lang: Lang) -> str:
    texts = TEXTS[lang]
    key, year = f"risk.reason.{reason.code}", reason.year
    amounts = [lei(amount, lang) for amount in reason.amounts]
    match reason.code:
        case "no_balance_sheet":
            return texts[key].format(year=year, newest=year - 1)
        case "revenue_drop":
            change = percent_change(*reason.amounts, lang, limit=30)
            return texts[key].format(before=amounts[0], after=amounts[1], previous=year - 1, year=year, change=change)
        case "debt_ratio":
            debt, assets = reason.amounts
            if not assets:
                return texts["risk.reason.debt_without_assets"].format(debt=amounts[0], year=year)
            share = _debt_share(debt, assets)
            return texts[key].format(percent=share, debt=amounts[0], assets=amounts[1], year=year)
        case "net_loss" | "large_debt":
            return texts[key].format(amount=amounts[0], year=year)
        case "low_cash" | "receivables":
            return texts[key].format(part=amounts[0], whole=amounts[1], year=year)
        case "partial":
            return texts[key].format(before=year - 1, year=year)
        case _:
            return texts[key].format(year=year)


def risk_section(report: Report, lang: Lang, explain: bool = True) -> Section:
    """The level with what is behind it, how often it came true, and its limits.

    `explain`: a state comes with the explanations of its flags, unless they stand right above the section.
    """
    texts = TEXTS[lang]
    title = texts["section.risk"]
    if (risk := report.risk) is None:
        return Section(title, [Line(texts["risk.not_in_report"])], [], [])
    lines = [_level_text(risk, lang)]
    notes = [texts[f"risk.{r.code}"] for r in risk.reasons if r.code in _RISK_NOTES]
    if risk.level == "state":
        lines += [texts[f"flag.{reason.code}.explanation"] for reason in _signs(risk) if explain]
        notes.insert(0, texts["risk.state"])
    else:
        lines += [_sign_text(reason, lang) for reason in _signs(risk)]
        if risk.level != "unknown":
            notes += [texts[f"risk.frequency.{risk.level}"], texts["risk.limits"]]
        if risk.year:
            notes.insert(0, texts["risk.based_on"].format(year=risk.year))
    return Section(title, [Line(line) for line in lines], notes, [])


# In the order of the rows.
_MEASURES = ("margin", "debt_ratio", "growth", "revenue_per_employee")
# A company's percentage beyond this, in thousandths, is not written out.
_HUGE = 10_000


def _measured(measure: str, value: int, lang: Lang) -> str:
    """A value of a measure: in lei, or in percent with one decimal."""
    if measure == "revenue_per_employee":
        return lei(value, lang)
    if abs(value) > _HUGE:
        key = "industry.over" if value > 0 else "industry.under"
        return TEXTS[lang][key]
    return localized(f"{Decimal(value) / 10:,.1f}%", lang).replace("-", "\u2212")


def _position(measure: str, found: Measure, lang: Lang) -> str:
    """Where the value stands against the quartiles."""
    if found.low is None:
        return TEXTS[lang]["industry.too_few"]
    place = "middle"
    # A value at the middle is neither above nor below, although a quartile can be the same.
    if found.value != found.middle:
        if found.value >= found.high:
            place = "above"
        elif found.value <= found.low:
            place = "below"
    return TEXTS[lang]["industry.middle" if place == "middle" else f"industry.{measure}.{place}"]


def _group(industry: Industry, level: int) -> str:
    return industry.caen[:level].ljust(len(industry.caen), "x")


def _industry_intro(industry: Industry, lang: Lang, clean: Callable[[str], str]) -> str:
    """The activity, the year, and the companies compared with: those of the margin, or of the first measure."""
    texts = TEXTS[lang]
    activity = f"{industry.caen} {clean(industry.name)}" if industry.name else industry.caen
    values = {"activity": activity, "year": industry.year}
    groups = [found for measure in _MEASURES if (found := getattr(industry, measure)) and found.level]
    if not groups:
        return texts["industry.intro.alone"].format(**values)
    first = groups[0]
    values["count"] = format_amount(first.companies, lang)
    if first.level == len(industry.caen):
        return texts["industry.intro"].format(**values)
    return texts["industry.intro.wider"].format(group=_group(industry, first.level), **values)


def industry_table(report: Report, lang: Lang, clean: Callable[[str], str] = str) -> IndustryTable | None:
    """How the company compares with its industry. None: the report is from before the comparison.

    `clean` is applied to the name of the activity, which is text from a source.
    """
    texts = TEXTS[lang]
    if (comparison := report.comparison) is None:
        return None
    header = [texts[f"industry.header.{column}"] for column in ("measure", "company", "middle", "position")]

    def sentence(text: str) -> IndustryTable:
        return IndustryTable("", header, [], [text])

    if (industry := comparison.industry) is None:
        return sentence(texts[f"industry.{comparison.status}"])
    if industry.margin is None:
        # Every measure needs revenue, and the margin needs nothing else.
        return sentence(texts["industry.no_revenue"].format(year=industry.year))
    rows, notes = [], []
    for measure in _MEASURES:
        label = texts[f"industry.{measure}"]
        if (found := getattr(industry, measure)) is None:
            rows.append([label, "—", "—", "—"])
            notes.append(texts[f"industry.no_{measure}"].format(year=industry.year, previous=industry.year - 1))
            continue
        if found.level and found.level < len(industry.caen):
            label = texts["industry.in_group"].format(measure=label, group=_group(industry, found.level))
        middle = "—" if found.middle is None else _measured(measure, found.middle, lang)
        rows.append([label, _measured(measure, found.value, lang), middle, _position(measure, found, lang)])
    intro = _industry_intro(industry, lang, clean)
    return IndustryTable(intro, header, rows, [*notes, texts["industry.note"]])


def _industry_section(table: IndustryTable, lang: Lang) -> Section:
    """The comparison as lines, for the command line."""
    header = table.header
    lines = [Line(table.intro)] if table.intro else []
    lines += [
        Line(f"{measure}: {value}; {header[2].lower()}: {middle}; {position}")
        for measure, value, middle, position in table.rows
    ]
    return Section(TEXTS[lang]["industry.title"], lines, table.notes, [])


def sections(report: Report, lang: Lang) -> list[Section]:
    """The details for the command line, but for the link to the list of tax debts."""
    texts = TEXTS[lang]
    results = {result.source: result for result in report.results}

    def without(title: str, result: SourceResult, text: str) -> Section:
        return Section(texts[title], [Line(text)], [], pages(result))

    found = [risk_section(report, lang, explain=False)]
    sheets = results["anaf_financials"]
    rows = balance(sheets, lang)
    if rows.years:
        found.append(
            Section(
                texts["details.balance"],
                _by_year(rows.years, rows.figures),
                [texts["figures.note"]],
                pages(sheets),
            )
        )
        ratios = _by_year(rows.years, rows.ratios) or [Line(texts["ratio.none"])]
        found.append(Section(texts["details.ratios"], ratios, [], pages(sheets)))
    else:
        line = result_line(report, sheets, lang)
        found += [without(title, sheets, line) for title in ("details.balance", "details.ratios")]
    if industry := industry_table(report, lang):
        found.append(_industry_section(industry, lang))

    found.append(tax_section(report, lang))

    cases = results["courts"]
    if cases.overview:
        overview = overview_section(cases, lang)
        found.append(overview._replace(notes=[*overview.notes, *source_notes("courts", lang)]))
        found.append(suing_section(cases, lang, _LISTED_PARTIES))
        if creditors := creditors_section(cases, lang, _LISTED_PARTIES):
            found.append(creditors)
    else:
        # A report from before the overview has cases, but nothing about their parties.
        line = (
            texts["details.not_in_report.many"] if cases.status == "ok" else source_line("courts", cases.status, lang)
        )
        found += [without(title, cases, line) for title in ("details.overview", "details.suing")]
    found += [awards_section(report, source, lang) for source in AWARD_TITLES]
    found.append(projects_section(report, lang))
    found.append(people_section(results["registry"], lang))
    return found
