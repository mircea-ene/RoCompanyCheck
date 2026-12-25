"""Builds the report on a company: from the cache, or by running the graph within the daily limit."""

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import aclosing, contextmanager
from datetime import timedelta

import asyncpg
from langchain_core.tracers.context import tracing_v2_callback_var
from langgraph.errors import NodeCancelledError
from langsmith import tracing_context
from pydantic import ValidationError

from company_check import db
from company_check.graph import Deps, Progress, build_graph
from company_check.logs import kind_of
from company_check.models import IMPORTED_SOURCES, SOURCES, WATCHED_SOURCES, Refusal, Report
from company_check.texts import Lang

# How long a report that lacks something is reused.
_INCOMPLETE_TTL = timedelta(minutes=15)
# Some large companies get partial court results every time, and checking them again can take up to two minutes.
# The sources that watches do not follow must not cause a paid check each time either: VIES and TED are free services
# that are often busy, and an import that is missing can take days.
_EXPECTED_GAP_TTL = timedelta(hours=6)

logger = logging.getLogger(__name__)


@contextmanager
def _without_tracing() -> Iterator[None]:
    """Keep LangSmith tracing off, whatever the environment says: traces would send report data to a third party."""
    # LangChain refuses to run when one of these old variables asks for tracing that is off.
    for name in ("LANGCHAIN_TRACING", "LANGCHAIN_HANDLER"):
        os.environ.pop(name, None)
    # LangChain's tracing_v2_enabled() is not a variable, and would trace in spite of the line below.
    token = tracing_v2_callback_var.set(None)
    try:
        # This outranks every environment variable.
        with tracing_context(enabled=False):
            yield
    finally:
        tracing_v2_callback_var.reset(token)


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
    if any(report.result(source) is None for source in SOURCES):
        return False
    # Made before the overview of the cases, or its list of creditors, existed.
    courts = report.result("courts")
    if courts.status == "ok" and (courts.overview is None or courts.overview.creditors is None):
        return False
    # Made before the older balance sheets.
    if report.result("anaf_financials").older is None:
        return False
    # A new check costs money, and cannot fill the gaps of an import.
    partial = {result.source for result in report.results if result.partial} - set(IMPORTED_SOURCES)
    failed = {
        result.source
        for result in report.results
        if result.status == "failed"
        or (result.representatives and result.representatives.status in ("failed", "not_imported"))
    }
    gaps = failed | partial - {"courts"}
    if report.summary_failed or gaps.intersection(WATCHED_SOURCES):
        limit = _INCOMPLETE_TTL
    elif failed or partial:
        limit = _EXPECTED_GAP_TTL
    else:
        limit = timedelta.max
    return deps.now() - report.created_at < min(limit, timedelta(hours=deps.settings.cache_hours))


async def _run(
    cui: int, lang: Lang, deps: Deps, on_progress: Callable[[Progress], Awaitable[None]]
) -> Report | Refusal:
    start = {"cui": cui, "lang": lang, "results": [], "sentences": [], "problems": [], "attempts": 0}
    state: dict = {"company": None, "results": [], "summary_failed": False}
    with _without_tracing():
        stream = build_graph(deps).astream(start, stream_mode=["updates", "custom"], version="v2")
        try:
            # Closed however the loop ends, or cancelling during `on_progress` would leave the sources running.
            async with aclosing(stream):
                async for part in stream:
                    if part["type"] == "custom":
                        try:
                            await on_progress(part["data"])
                        except Exception as error:
                            logger.warning("the progress callback failed: %s", kind_of(error))
                        continue
                    for update in part["data"].values():
                        results = state["results"] + update.get("results", [])
                        # A failure in the first round counts even if the repair does not fail.
                        failed = state["summary_failed"] or update.get("summary_failed", False)
                        state |= update | {"results": results, "summary_failed": failed}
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
        summary_failed=state["summary_failed"],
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
        try:
            await db.save_report(deps.pool, cui, lang, outcome.model_dump_json(), outcome.created_at)
        except Exception as error:
            # The report is finished: losing the cache entry must not lose it.
            logger.error("the report could not be saved: %s", kind_of(error))
    return outcome
