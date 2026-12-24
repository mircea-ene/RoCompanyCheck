"""What the command line, the bot's messages and the PDF share when they present a report."""

from collections.abc import Sequence
from datetime import date, datetime
from typing import NamedTuple
from zoneinfo import ZoneInfo

from company_check.models import Company, Fact, Report, SourceResult
from company_check.texts import TEXTS, Lang, format_date

BUCHAREST = ZoneInfo("Europe/Bucharest")
# The registry's file comes out about monthly, so older data means that something is wrong.
_OLD_AFTER_DAYS = 60


class Page(NamedTuple):
    """One page a source was checked at, and the facts found there."""

    url: str
    retrieved_at: datetime | None
    as_of: date | None
    facts: list[Fact]


def number_of(source: str) -> str:
    """Whether the name of the source is singular or plural, which decides the words about it in Romanian."""
    return "one" if source == "anaf_company" else "many"


def status_text(source: str, status: str, lang: Lang) -> tuple[str, str]:
    """The name of a source and how well it was checked."""
    name = TEXTS[lang][f"source.{source}"]
    return f"{name[0].upper()}{name[1:]}", TEXTS[lang][f"status.{number_of(source)}.{status}"]


def source_line(source: str, status: str, lang: Lang) -> str:
    return ": ".join(status_text(source, status, lang))


def status_of(result: SourceResult) -> str:
    return "partial" if result.partial and result.status != "failed" else result.status


def has_gaps(results: Sequence[SourceResult]) -> bool:
    """Whether something could not be checked, so that no flags does not mean that there is nothing to flag."""
    return any(result.status == "failed" or result.partial for result in results)


def no_flags(report: Report, lang: Lang) -> str:
    return TEXTS[lang]["report.no_flags.gaps" if has_gaps(report.results) else "report.no_flags"]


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
    return [TEXTS[lang]["report.matched_by_name"], TEXTS[lang]["report.unencrypted"]]


def is_old(file_date: date, today: date) -> bool:
    """Whether newer registry data should have been there long ago."""
    return (today - file_date).days > _OLD_AFTER_DAYS


def old_registry(file_date: date | None, today: date, lang: Lang) -> list[str]:
    """That the registry data is old, if it is."""
    if file_date is None or not is_old(file_date, today):
        return []
    return [TEXTS[lang]["registry.old"].format(date=format_date(file_date, lang))]


def result_notes(report: Report, result: SourceResult, lang: Lang) -> list[str]:
    """What the reader must know about a source in this report."""
    if result.source == "registry":
        return old_registry(result.as_of, report.created_at.astimezone(BUCHAREST).date(), lang)
    return source_notes(result.source, lang)
