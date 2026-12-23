"""Command line entry point."""

import argparse
import asyncio
import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx

from company_check.config import Settings
from company_check.cui import InvalidCui, parse_cui
from company_check.db import create_pool, init_schema
from company_check.graph import Progress, mermaid_document, open_deps
from company_check.models import Report, SourceResult
from company_check.report import build_report
from company_check.sources.onrc import ImportFailedError, import_latest
from company_check.texts import TEXTS, Lang, format_date, printable

logger = logging.getLogger(__name__)


async def _import_onrc(force: bool) -> None:
    pool = await create_pool(Settings())
    try:
        await init_schema(pool)
        async with httpx.AsyncClient() as client:
            await import_latest(pool, client, force=force)
    finally:
        await pool.close()


def _source_line(source: str, status: str, lang: Lang) -> str:
    name = TEXTS[lang][f"source.{source}"]
    return f"{name[0].upper()}{name[1:]}: {TEXTS[lang][f'status.{status}']}"


def _day(moment: datetime, lang: Lang) -> str:
    return format_date(moment.astimezone(ZoneInfo("Europe/Bucharest")).date(), lang)


def _checked_line(url: str, retrieved_at: datetime | None, as_of: date | None, source: str, lang: Lang) -> str:
    dates = []
    if retrieved_at:
        dates.append(TEXTS[lang]["report.retrieved"].format(date=_day(retrieved_at, lang)))
    # The registry is a monthly file, so its own date matters too.
    if source == "registry" and as_of:
        dates.append(TEXTS[lang]["report.file_date"].format(date=format_date(as_of, lang)))
    return f"  {url} ({', '.join(dates)})"


def _source_lines(result: SourceResult, lang: Lang) -> list[str]:
    """A source's status, then each page it was checked at, with the dates."""
    status = "partial" if result.partial and result.status != "failed" else result.status
    links = [_checked_line(f.source_url, f.retrieved_at, f.as_of, result.source, lang) for f in result.facts]
    if not links and result.url:
        links = [_checked_line(result.url, result.retrieved_at, result.as_of, result.source, lang)]
    return [f"- {_source_line(result.source, status, lang)}", *dict.fromkeys(links)]


def _report_text(report: Report, lang: Lang) -> str:
    texts = TEXTS[lang]
    company = report.company
    flags = [f"- {texts[f'flag.{f.code}.title']}: {texts[f'flag.{f.code}.explanation']}" for f in report.flags]
    lines = [
        "",
        company.name,
        ", ".join(filter(None, [f"CUI {company.cui}", company.reg_no])),
        "",
        texts["report.summary"],
        *(f"- {sentence.text}" for sentence in report.sentences),
        "",
        texts["report.flags"],
        *(flags or [f"- {texts['report.no_flags']}"]),
        "",
        texts["report.sources"],
        *(line for result in report.results for line in _source_lines(result, lang)),
        "",
        texts["report.disclaimer"],
    ]
    # Each is one line, so whatever a source wrote cannot clear the screen or start a line of its own.
    return "\n".join(map(printable, lines))


async def _check(cui: int, lang: Lang, force: bool) -> bool:
    """Print the progress and the report, or why there is none. Return whether there is a report."""

    async def on_progress(event: Progress) -> None:
        print(_source_line(event.source, event.status, lang), flush=True)

    async with open_deps() as deps:
        outcome = await build_report(cui, lang, deps, on_progress, force=force)
    if isinstance(outcome, Report):
        print(_report_text(outcome, lang))
        return True
    print(TEXTS[lang][f"refusal.{outcome.reason}"])
    return False


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="company-check", description="Check Romanian companies from Telegram.")
    commands = parser.add_subparsers(dest="command")
    import_onrc = commands.add_parser("import-onrc", help="import the trade registry from data.gov.ro")
    import_onrc.add_argument("--force", action="store_true", help="import even if this file date is already there")
    check = commands.add_parser("check", help="check one company and print the report")
    check.add_argument("cui", help="the company's CUI, with or without RO")
    check.add_argument("--lang", choices=("ro", "en"), default="en")
    check.add_argument("--force", action="store_true", help="check again even if a recent report is stored")
    commands.add_parser("graph", help="print the workflow diagram, the content of docs/graph.md")
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return
    if args.command == "graph":
        print(mermaid_document(), end="")
        return

    level = logging.WARNING if args.command == "check" else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.command == "check":
        try:
            cui = parse_cui(args.cui)
        except InvalidCui as error:
            print(TEXTS[args.lang][f"cui.{error.reason}"])
            raise SystemExit(2) from None
        action, run = "check", _check(cui, args.lang, args.force)
    else:
        action, run = "import", _import_onrc(args.force)
    try:
        succeeded = asyncio.run(run)
    except ImportFailedError as error:
        logger.error("import failed: %s", error)
        raise SystemExit(1) from None
    except Exception as error:
        # Only the kind of error: its message could hold connection details or data.
        logger.error("%s failed: %s", action, type(error).__name__)
        raise SystemExit(1) from None
    if succeeded is False:
        raise SystemExit(1)
