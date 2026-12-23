"""Command line entry point."""

import argparse
import asyncio
import logging

import httpx

from company_check.config import Settings
from company_check.db import create_pool, init_schema
from company_check.sources.onrc import ImportFailedError, import_latest

logger = logging.getLogger(__name__)


async def _import_onrc(force: bool) -> None:
    pool = await create_pool(Settings())
    try:
        await init_schema(pool)
        async with httpx.AsyncClient() as client:
            await import_latest(pool, client, force=force)
    finally:
        await pool.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="company-check", description="Check Romanian companies from Telegram.")
    commands = parser.add_subparsers(dest="command")
    import_onrc = commands.add_parser("import-onrc", help="import the trade registry from data.gov.ro")
    import_onrc.add_argument("--force", action="store_true", help="import even if this file date is already there")
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(_import_onrc(args.force))
    except ImportFailedError as error:
        logger.error("import failed: %s", error)
        raise SystemExit(1) from None
    except Exception as error:
        # Only the kind of error: its message could hold connection details or data.
        logger.error("import failed: %s", type(error).__name__)
        raise SystemExit(1) from None
