"""Builds the report on a company: from the cache, or by running the graph within the daily limit."""

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta

import asyncpg
from langgraph.errors import NodeCancelledError
from langsmith import tracing_context
from pydantic import ValidationError

from company_check import db
from company_check.graph import SOURCES, Deps, Progress, build_graph
from company_check.models import Refusal, Report
from company_check.texts import Lang

# How long a report with a source that failed or was checked only in part is reused.
_INCOMPLETE_TTL = timedelta(minutes=15)

logger = logging.getLogger(__name__)


@contextmanager
def _without_tracing() -> Iterator[None]:
    """Keep LangSmith tracing off, whatever the environment says: traces would send report data to a third party."""
    # LangChain refuses to run when one of these old variables asks for tracing that is off.
    for name in ("LANGCHAIN_TRACING", "LANGCHAIN_HANDLER"):
        os.environ.pop(name, None)
    # This outranks every environment variable.
    with tracing_context(enabled=False):
        yield


async def _stored(pool: asyncpg.Pool, cui: int, lang: Lang) -> Report | None:
    text = await db.fetch_report(pool, cui, lang)
    if text is None:
        return None
    try:
        return Report.model_validate_json(text)
    except ValidationError:
        # Saved by an earlier version of the code.
        logger.warning("the stored report of %d no longer parses", cui)
        return None


async def load_latest(pool: asyncpg.Pool, cui: int, lang: Lang) -> Report | None:
    """The last report saved for the company in this language, however old."""
    return await _stored(pool, cui, lang)


def _is_fresh(report: Report, deps: Deps) -> bool:
    complete = all(result.status != "failed" and not result.partial for result in report.results)
    ttl = timedelta(hours=deps.settings.cache_hours) if complete else _INCOMPLETE_TTL
    return deps.now() - report.created_at < ttl


async def _run(
    cui: int, lang: Lang, deps: Deps, on_progress: Callable[[Progress], Awaitable[None]]
) -> Report | Refusal:
    start = {"cui": cui, "lang": lang, "results": [], "sentences": [], "problems": [], "attempts": 0}
    state: dict = {"company": None, "results": []}
    with _without_tracing():
        stream = build_graph(deps).astream(start, stream_mode=["updates", "custom"], version="v2")
        try:
            async for part in stream:
                if part["type"] == "custom":
                    try:
                        await on_progress(part["data"])
                    except Exception as error:
                        logger.warning("the progress callback failed: %s", type(error).__name__)
                    continue
                for update in part["data"].values():
                    results = state["results"] + update.get("results", [])
                    state |= update | {"results": results}
        except NodeCancelledError:
            # A node raised CancelledError itself, which LangGraph turns into an error of its own.
            raise asyncio.CancelledError from None

    company = state["company"]
    if company is None:
        return Refusal(reason="not_found" if state["results"][0].status == "not_found" else "unavailable")
    if not company.is_legal_entity:
        return Refusal(reason="not_legal_entity")
    return Report(
        company=company,
        results=sorted(state["results"], key=lambda result: SOURCES.index(result.source)),
        flags=state["flags"],
        sentences=state["summary"],
        created_at=deps.now(),
    )


async def build_report(
    cui: int,
    lang: Lang,
    deps: Deps,
    on_progress: Callable[[Progress], Awaitable[None]],
    force: bool = False,
) -> Report | Refusal:
    """Return the report on the company, or why there is none.

    A report that is still fresh is returned from the cache, without progress events, unless `force` is true.
    Every other call counts towards the daily limit.
    """
    if not force:
        cached = await _stored(deps.pool, cui, lang)
        if cached and _is_fresh(cached, deps):
            return cached
    if not await db.count_check(deps.pool, deps.today(), deps.settings.daily_reports_total):
        return Refusal(reason="daily_limit")
    outcome = await _run(cui, lang, deps, on_progress)
    if isinstance(outcome, Report):
        await db.save_report(deps.pool, cui, lang, outcome.model_dump_json(), outcome.created_at)
    return outcome
