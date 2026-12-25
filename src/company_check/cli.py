"""Command line entry point."""

import argparse
import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx
from pydantic import ValidationError

from company_check.bot import run_bot
from company_check.config import LogSettings, Settings
from company_check.cui import InvalidCui, parse_cui
from company_check.db import SchemaError, create_pool, init_schema
from company_check.details import RNPM_URL, TAX_DEBTS_URL, risk_line, sections
from company_check.find import InvalidName, find_companies
from company_check.graph import Progress, bucharest_today, mermaid_document, open_deps
from company_check.logs import configure, kind_of
from company_check.models import Report, SourceResult
from company_check.presentation import (
    DATED_SOURCES,
    NOTED_SOURCES,
    dates,
    identifiers,
    imported_pages,
    missing_quarters,
    missing_years,
    no_flags,
    not_in_report,
    old_registry,
    pages,
    project_dates,
    project_gaps,
    result_line,
    result_notes,
    source_line,
    summary_texts,
)
from company_check.report import build_report
from company_check.sources import balances, funds, sanctions, seap
from company_check.sources.common import ImportFailedError
from company_check.sources.onrc import import_latest
from company_check.texts import TEXTS, Lang, format_date, printable

logger = logging.getLogger(__name__)


async def _import(importer: Callable[..., Awaitable[object]], force: bool) -> None:
    pool = await create_pool(Settings())
    try:
        await init_schema(pool)
        async with httpx.AsyncClient() as client:
            await importer(pool, client, force=force)
    finally:
        await pool.close()


async def _find(name: str, lang: Lang) -> bool:
    """Print the companies with this name or a similar one. Return whether there are any."""
    texts = TEXTS[lang]
    pool = await create_pool(Settings())
    try:
        await init_schema(pool)
        found = await find_companies(pool, name)
    finally:
        await pool.close()
    if found is None:
        print(texts["find.not_imported"])
        return False
    file_date = format_date(found.file_date, lang)
    old = old_registry(found.file_date, bucharest_today(), lang)
    if not found.matches:
        print(texts["find.none"].format(date=file_date), *old, sep="\n")
        return False
    for match in found.matches:
        struck_off = texts["find.struck_off"] if match.struck_off else ""
        print(
            printable(", ".join(filter(None, [match.name, match.county, f"CUI {match.cui}", match.reg_no, struck_off])))
        )
    if found.more:
        print(texts["find.more"])
    print(texts["find.source"].format(date=file_date), *old, sep="\n")
    return True


def _source_lines(report: Report, result: SourceResult, lang: Lang) -> list[str]:
    """A source's status, then each page it was checked at, with the dates."""
    links = []
    for page in [*pages(result), *imported_pages(result)]:
        # These are files, so their own date matters too.
        as_of = page.as_of if result.source in DATED_SOURCES else None
        links.append(f"  {page.url} ({dates(page.retrieved_at, as_of, lang)})")
    notes = [f"  {note}" for note in result_notes(report, result, lang)] if result.source in NOTED_SOURCES else []
    about = [*missing_quarters(result, lang), *project_dates(result, lang), *project_gaps(result, lang)]
    notes += [f"  {text}" for text in [*about, *missing_years(result, lang)]]
    return [f"- {result_line(report, result, lang)}", *links, *notes]


def _details_lines(report: Report, lang: Lang) -> list[str]:
    lines = []
    for section in sections(report, lang):
        lines += ["", section.title]
        for line in section.lines:
            lines.append(f"- {f'{line.name}: ' if line.name else ''}{line.text}{f' ({line.url})' if line.url else ''}")
        lines += section.notes
        lines += [f"  {page.url} ({dates(page.retrieved_at, page.as_of, lang)})" for page in section.pages]
    texts = TEXTS[lang]
    by_hand = (("details.taxes", TAX_DEBTS_URL), ("details.pledges", RNPM_URL))
    return [*lines, *(line for key, url in by_hand for line in ("", texts[key], texts[f"{key}_note"], url))]


def _report_text(report: Report, lang: Lang, details: bool) -> str:
    texts = TEXTS[lang]
    company = report.company
    flags = [f"- {texts[f'flag.{f.code}.title']}: {texts[f'flag.{f.code}.explanation']}" for f in report.flags]
    level = risk_line(report, lang)
    lines = [
        "",
        company.name,
        identifiers(company),
        *([level] if level else []),
        "",
        texts["report.summary"],
        *(f"- {sentence}" for sentence in summary_texts(report)),
        "",
        texts["report.flags"],
        *(flags or [f"- {no_flags(report, lang)}"]),
        *(_details_lines(report, lang) if details else []),
        "",
        texts["report.sources"],
        *(line for result in report.results for line in _source_lines(report, result, lang)),
        *(f"- {name}: {text}" for name, text in not_in_report(report, lang)),
        "",
        texts["report.disclaimer"],
    ]
    # Each is one line, so whatever a source wrote cannot clear the screen or start a line of its own.
    return "\n".join(map(printable, lines))


async def _check(cui: int, lang: Lang, force: bool, details: bool) -> bool:
    """Print the progress and the report, or why there is none. Return whether there is a report."""

    async def on_progress(event: Progress) -> None:
        print(source_line(event.source, event.status, lang, event.older), flush=True)

    async with open_deps() as deps:
        outcome = await build_report(cui, lang, deps, on_progress, force=force)
    if isinstance(outcome, Report):
        print(_report_text(outcome, lang, details))
        return True
    print(TEXTS[lang][f"refusal.{outcome.reason}"])
    return False


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="company-check", description="Check Romanian companies from Telegram.")
    commands = parser.add_subparsers(dest="command")
    import_onrc = commands.add_parser("import-onrc", help="import the trade registry from data.gov.ro")
    import_onrc.add_argument(
        "--force", action="store_true", help="import even if files of this date, or newer ones, are already there"
    )
    import_contracts = commands.add_parser("import-contracts", help="import the public contracts from data.gov.ro")
    import_contracts.add_argument(
        "--force",
        action="store_true",
        help="import even if these files, or newer ones, are already there, or a quarter imported before has no file",
    )
    import_funds = commands.add_parser(
        "import-eu-funds", help="import the EU-funded projects from data.gov.ro, after the trade registry"
    )
    import_funds.add_argument(
        "--force",
        action="store_true",
        help="import even if these files are already there, or a list imported before cannot be read now",
    )
    import_sanctions = commands.add_parser("import-sanctions", help="import the EU sanctions list")
    import_sanctions.add_argument(
        "--force",
        action="store_true",
        help="import even if this list is already there, or is older or much shorter than the one that is there",
    )
    import_balances = commands.add_parser(
        "import-balances", help="import the balance sheets of 2008-2025 from data.gov.ro"
    )
    import_balances.add_argument(
        "--force",
        action="store_true",
        help="import even if these files are already there, or a year imported before has no file or is much smaller",
    )
    check = commands.add_parser("check", help="check one company and print the report")
    check.add_argument("cui", help="the company's CUI, with or without RO")
    check.add_argument("--lang", choices=("ro", "en"), default="en")
    check.add_argument("--force", action="store_true", help="check again even if a recent report is stored")
    check.add_argument("--details", action="store_true", help="also print the figures, the parties in court and more")
    find = commands.add_parser("find", help="find companies by name in the imported trade registry")
    find.add_argument("name", nargs="+", help="the company's name, or a part of it")
    find.add_argument("--lang", choices=("ro", "en"), default="en")
    commands.add_parser("bot", help="run the Telegram bot until Ctrl+C")
    commands.add_parser("graph", help="print the workflow diagram, the content of docs/graph.md")
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return
    if args.command == "graph":
        print(mermaid_document(), end="")
        return

    try:
        log_format = LogSettings().log_format
    except ValidationError:
        raise SystemExit("LOG_FORMAT must be text or json") from None
    configure(log_format, logging.WARNING if args.command in ("check", "find") else logging.INFO)
    if args.command == "bot":
        action, run = "bot", run_bot()
    elif args.command == "check":
        try:
            cui = parse_cui(args.cui)
        except InvalidCui as error:
            print(TEXTS[args.lang][f"cui.{error.reason}"])
            raise SystemExit(2) from None
        action, run = "check", _check(cui, args.lang, args.force, args.details)
    elif args.command == "find":
        action, run = "find", _find(" ".join(args.name), args.lang)
    elif args.command == "import-contracts":
        action, run = "import", _import(seap.import_latest, args.force)
    elif args.command == "import-eu-funds":
        action, run = "import", _import(funds.import_latest, args.force)
    elif args.command == "import-sanctions":
        action, run = "import", _import(sanctions.import_latest, args.force)
    elif args.command == "import-balances":
        action, run = "import", _import(balances.import_latest, args.force)
    else:
        action, run = "import", _import(import_latest, args.force)
    try:
        succeeded = asyncio.run(run)
    except InvalidName:
        print(TEXTS[args.lang]["find.length"])
        raise SystemExit(2) from None
    except (ImportFailedError, SchemaError) as error:
        logger.error("%s failed: %s", action, error)
        raise SystemExit(1) from None
    except Exception as error:
        # Only the kind of error: its message could hold connection details or data.
        logger.error("%s failed: %s", action, kind_of(error))
        raise SystemExit(1) from None
    if succeeded is False:
        raise SystemExit(1)
