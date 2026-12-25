"""What the command line, the bot's messages and the PDF share when they present a report."""

from collections.abc import Sequence
from datetime import date, datetime
from typing import NamedTuple
from zoneinfo import ZoneInfo

from company_check.models import FLAG_SOURCES, SOURCES, Company, Fact, Report, SourceResult
from company_check.rules import checked_balance_years
from company_check.sources.common import DATASET_URL
from company_check.sources.sanctions import OLD_AFTER
from company_check.texts import TEXTS, Lang, format_date, format_quarter

BUCHAREST = ZoneInfo("Europe/Bucharest")
# The registry's file comes out about monthly, so older data means that something is wrong.
_OLD_AFTER_DAYS = 60
# The sources whose name is singular, and feminine in Romanian.
_SINGULAR = ("anaf_company", "vies", "sanctions")
# Those read from a file with a date of its own, which the command line shows beside the day of the import.
DATED_SOURCES = ("registry", "contracts", "sanctions")
# Those whose `result_notes` the command line shows among the sources. It leaves out what is always true of the courts.
NOTED_SOURCES = ("registry", "vies", "tenders", "sanctions")
_DATE_KEYS = (
    "registration_date",
    "vat_since",
    "inactive_since",
    "reactivated_on",
    "deregistered_on",
    "searched_from",
    "case_date",
)


class Page(NamedTuple):
    """One page a source was checked at, and the facts found there."""

    url: str
    retrieved_at: datetime | None
    as_of: date | None
    facts: list[Fact]


def year_runs(years: Sequence[int]) -> list[tuple[int, int]]:
    """The first and last year of each run of years that follow each other, of years in order."""
    runs: list[tuple[int, int]] = []
    for year in years:
        if runs and year == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], year)
        else:
            runs.append((year, year))
    return runs


def missing_runs(years: Sequence[int], lang: Lang) -> list[str]:
    """That these years, in order, could not be checked: a sentence for each run of years that follow each other."""
    texts = TEXTS[lang]
    return [
        texts["years.one"].format(years=first) if first == last else texts["years.range"].format(first=first, last=last)
        for first, last in year_runs(years)
    ]


def missing_years(result: SourceResult, lang: Lang) -> list[str]:
    """The older balance sheets of a source that could not be checked."""
    return missing_runs(result.older.missing if result.older else [], lang)


def number_of(source: str) -> str:
    """Whether the name of the source is singular or plural, which decides the words about it in Romanian."""
    return "one" if source in _SINGULAR else "many"


def _name(source: str, lang: Lang) -> str:
    name = TEXTS[lang][f"source.{source}"]
    return f"{name[0].upper()}{name[1:]}"


class OlderOnly(NamedTuple):
    """Balance sheets that are only from older years: the live years, which have none, and the newest that was found."""

    first: int
    last: int
    newest: int


def older_only(result: SourceResult, checked: date) -> OlderOnly | None:
    """ "No data found" would be wrong above the older balance sheets of a source checked on `checked`."""
    if result.status != "not_found" or result.partial or not result.older:
        return None
    years = [fact.as_of.year for fact in result.older.facts if fact.value is not None and fact.as_of]
    if not years:
        return None
    live = checked_balance_years(checked)
    return OlderOnly(live[0], live[-1], max(years))


def status_text(source: str, status: str, lang: Lang, older: OlderOnly | None = None) -> tuple[str, str]:
    """The name of a source and how well it was checked."""
    text = TEXTS[lang][f"status.{number_of(source)}.{'older' if older else status}"]
    return _name(source, lang), text.format(**older._asdict()) if older else text


def source_line(source: str, status: str, lang: Lang, older: OlderOnly | None = None) -> str:
    return ": ".join(status_text(source, status, lang, older))


def result_status(report: Report, result: SourceResult, lang: Lang) -> tuple[str, str]:
    """`status_text` of a source of this report."""
    older = older_only(result, report.created_at.astimezone(BUCHAREST).date())
    return status_text(result.source, status_of(result), lang, older)


def result_line(report: Report, result: SourceResult, lang: Lang) -> str:
    return ": ".join(result_status(report, result, lang))


def not_in_report(report: Report, lang: Lang, sources: Sequence[str] = SOURCES) -> list[tuple[str, str]]:
    """The name of each of `sources` that was added after this report was made, and that it is not in it."""
    lacking = [source for source in sources if report.result(source) is None]
    return [(_name(source, lang), TEXTS[lang][f"details.not_in_report.{number_of(source)}"]) for source in lacking]


def status_of(result: SourceResult) -> str:
    return "partial" if result.partial and result.status != "failed" else result.status


def has_gaps(results: Sequence[SourceResult]) -> bool:
    """Whether something could not be checked, so that no flags does not mean that there is nothing to flag."""
    return any(result.status == "failed" or result.partial for result in results)


def _lacks_flag_source(report: Report) -> bool:
    """Whether the report is from before a source that can raise a flag."""
    return any(report.result(source) is None for source in FLAG_SOURCES)


# What stored reports say that no check raised a flag, and the text of now that says it.
_EARLIER_NO_FLAGS = {
    "None of the automatic checks raised a flag.": ("en", "summary.no_flags"),
    "The checks that could be made raised no flag, but not everything could be checked.": (
        "en",
        "summary.no_flags.gaps",
    ),
    "Niciuna dintre verificările automate nu a ridicat un semnal.": ("ro", "summary.no_flags"),
    "Verificările care s-au putut face nu au ridicat niciun semnal, dar nu totul a putut fi verificat.": (
        "ro",
        "summary.no_flags.gaps",
    ),
}


# The same for the words before the statuses that the registry also lists.
_EARLIER_STATUSES = {
    "which did not raise a flag: ": "which did not raise a warning flag: ",
    "care nu au ridicat un semnal: ": "care nu au ridicat un semnal de avertizare: ",
}


def _reworded(text: str) -> str:
    if now := _EARLIER_NO_FLAGS.get(text):
        lang, key = now
        return TEXTS[lang][key]
    for old, new in _EARLIER_STATUSES.items():
        text = text.replace(old, new, 1)
    return text


def summary_texts(report: Report) -> list[str]:
    """The sentences of the summary, as they are shown.

    That no check raised a flag was written when the report had every source of its time. Now it would claim too much.
    """
    said = [_reworded(sentence.text) for sentence in report.sentences]
    replaced = {}
    if _lacks_flag_source(report):
        replaced = {texts["summary.no_flags"]: texts["summary.no_flags.gaps"] for texts in TEXTS.values()}
    return [replaced.get(text, text) for text in said]


def no_flags(report: Report, lang: Lang) -> str:
    return TEXTS[lang][
        "report.no_flags.gaps" if _lacks_flag_source(report) or has_gaps(report.results) else "report.no_flags"
    ]


def value_text(fact: Fact, lang: Lang) -> str:
    """The value of a fact in words. It may be text from a source."""
    if isinstance(fact.value, bool):
        return TEXTS[lang]["yes" if fact.value else "no"]
    if fact.key in _DATE_KEYS:
        try:
            return format_date(date.fromisoformat(str(fact.value)), lang)
        except ValueError:
            pass
    return str(fact.value)


def pages(result: SourceResult) -> list[Page]:
    """The pages of a source, in the order of its facts. A source that found nothing may still have one."""
    found: dict[str, Page] = {}
    for fact in result.facts:
        # Each fact has its own time of retrieval, a moment apart: the first one stands for the page.
        page = found.setdefault(fact.source_url, Page(fact.source_url, fact.retrieved_at, fact.as_of, []))
        page.facts.append(fact)
    if not found and result.url:
        return [Page(result.url, result.retrieved_at, result.as_of, [])]
    return list(found.values())


def imported_pages(result: SourceResult) -> list[Page]:
    """Where the imported balance sheets are from: one page, the newest year's, with the date of the import. Or none.

    `pages` follows `facts`, which these are not in.
    """
    older = result.older.facts if result.older else []
    imported = [fact for fact in older if fact.source_url.startswith(DATASET_URL)]
    if not imported:
        return []
    newest = max(imported, key=lambda fact: fact.as_of)
    return [Page(newest.source_url, newest.retrieved_at, None, [])]


def day(moment: datetime, lang: Lang) -> str:
    """The date in Romania."""
    return format_date(moment.astimezone(BUCHAREST).date(), lang)


def dates(retrieved_at: datetime | None, as_of: date | None, lang: Lang) -> str:
    """When a page was retrieved, and the date of its data."""
    parts = []
    if retrieved_at:
        parts.append(TEXTS[lang]["report.retrieved"].format(date=day(retrieved_at, lang)))
    if as_of:
        parts.append(TEXTS[lang]["report.file_date"].format(date=format_date(as_of, lang)))
    return ", ".join(parts)


def identifiers(company: Company) -> str:
    return ", ".join(filter(None, [f"CUI {company.cui}", company.reg_no]))


def source_notes(source: str, lang: Lang) -> list[str]:
    """What the reader must know about how a source was checked."""
    if source != "courts":
        return []
    return [TEXTS[lang]["report.matched_by_name"]]


def is_old(file_date: date, today: date) -> bool:
    """Whether newer registry data should have been there long ago."""
    return (today - file_date).days > _OLD_AFTER_DAYS


def old_registry(file_date: date | None, today: date, lang: Lang) -> list[str]:
    """That the registry data is old, if it is."""
    if file_date is None or not is_old(file_date, today):
        return []
    return [TEXTS[lang]["registry.old"].format(date=format_date(file_date, lang))]


def _sanction_notes(result: SourceResult, lang: Lang) -> list[str]:
    """What the comparison with the EU sanctions list found, first, and how to read it."""
    if result.status == "failed":
        return []
    texts, listed_on = TEXTS[lang], format_date(result.as_of, lang)
    matches = next(fact.value for fact in result.facts if fact.key == "matches")
    key = "none" if not matches else "one" if matches == 1 else "many"
    return [
        texts[f"sanctions.{key}"].format(date=listed_on, count=matches),
        *([texts["sanctions.unsure"]] if matches else []),
        texts["sanctions.people"],
        texts["sanctions.checked"].format(date=listed_on, checked=day(result.retrieved_at, lang)),
        # Nothing else makes the result partial.
        *([texts["sanctions.old"].format(days=OLD_AFTER.days)] if result.partial else []),
    ]


def _tender_notes(result: SourceResult, lang: Lang) -> list[str]:
    """That there may be more EU tenders than were counted, which does not make the result partial if some were."""
    if not (awards := result.awards):
        return []
    texts, notes = TEXTS[lang], []
    if awards.more and awards.total:
        notes.append(texts["tenders.total"].format(count=texts["awards.at_least"].format(count=awards.total)))
    if awards.unmatched:
        notes.append(texts["tenders.unmatched"].format(count=awards.unmatched))
    return notes


def result_notes(report: Report, result: SourceResult, lang: Lang) -> list[str]:
    """What the reader must know about a source in this report."""
    if result.source == "registry":
        return old_registry(result.as_of, report.created_at.astimezone(BUCHAREST).date(), lang)
    if result.source == "sanctions":
        return _sanction_notes(result, lang)
    if result.source == "tenders":
        return _tender_notes(result, lang)
    if any(fact.id == "vies.valid" and fact.value is False for fact in result.facts):
        return [TEXTS[lang]["vies.invalid"]]
    return source_notes(result.source, lang)


def project_dates(result: SourceResult, lang: Lang) -> list[str]:
    """The programmes whose lists of EU-funded projects were checked, by the date of the list, the newest first."""
    if not result.projects or not result.projects.programmes:
        return []
    by_date: dict[date, list[str]] = {}
    for programme, as_of in result.projects.programmes.items():
        by_date.setdefault(as_of, []).append(programme)
    lists = [f"{format_date(as_of, lang)} ({', '.join(by_date[as_of])})" for as_of in sorted(by_date, reverse=True)]
    return [TEXTS[lang]["funds.covered"].format(lists=", ".join(lists))]


def project_gaps(result: SourceResult, lang: Lang) -> list[str]:
    """What could not be told about EU-funded projects, and why."""
    if not (projects := result.projects):
        return []
    gaps = []
    if projects.missing:
        gaps.append(TEXTS[lang]["funds.missing"].format(programmes=", ".join(projects.missing)))
    if projects.unclear:
        gaps.append(TEXTS[lang]["funds.unclear"].format(count=projects.unclear))
    if projects.unlisted:
        gaps.append(TEXTS[lang]["funds.unlisted"])
    return gaps


def missing_quarters(result: SourceResult, lang: Lang) -> list[str]:
    """That quarters of public contracts are missing, if they are, and which."""
    if not result.awards or not result.awards.missing:
        return []
    quarters = ", ".join(format_quarter(quarter, lang) for quarter in result.awards.missing)
    return [TEXTS[lang]["contracts.missing"].format(quarters=quarters)]
