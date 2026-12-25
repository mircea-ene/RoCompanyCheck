"""Builds the report on a company: from the cache, or by running the graph within the daily limit."""

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import aclosing, contextmanager
from datetime import timedelta
from functools import partial

import asyncpg
from langchain_core.tracers.context import tracing_v2_callback_var
from langgraph.errors import NodeCancelledError
from langsmith import tracing_context
from pydantic import ValidationError

from company_check import db
from company_check.graph import FETCHING, Deps, Progress, build_graph
from company_check.logs import kind_of
from company_check.models import IMPORTED_SOURCES, SOURCES, WATCHED_SOURCES, Refusal, Report, SourceResult
from company_check.risk import assess
from company_check.rules import evaluate
from company_check.summary import template_summary
from company_check.texts import Lang

# How long a report that lacks something is reused.
_INCOMPLETE_TTL = timedelta(minutes=15)
# Some large companies get partial court results every time, and checking them again can take up to two minutes.
# The sources that watches do not follow must not cause a paid check each time either: VIES and TED are free services
# that are often busy, and an import that is missing can take days.
_EXPECTED_GAP_TTL = timedelta(hours=6)
# How long the courts may still take, once all the rest is done, before the report is shown without them.
_PRELIMINARY_AFTER_SECONDS = 2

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
    # Made before the risk level.
    if report.risk is None:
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


def _results(state: dict) -> list[SourceResult]:
    return sorted(state["results"], key=lambda result: SOURCES.index(result.source))


def _without_courts(state: dict, lang: Lang, deps: Deps) -> Report:
    results = _results(state)
    flags = evaluate(results, deps.today())
    pending = ["courts"]
    return Report(
        company=state["company"],
        results=results,
        flags=flags,
        sentences=template_summary(results, flags, lang, state["sentences"], pending=pending),
        created_at=deps.now(),
        summary_failed=state["summary_failed"],
        pending=pending,
        comparison=state.get("comparison"),
    )


async def _show_preliminary(
    courts_done: asyncio.Event,
    build: Callable[[], Report],
    on_preliminary: Callable[[Report], Awaitable[None]],
) -> None:
    """Give `on_preliminary` the report without the courts, unless they answer soon."""
    try:
        await asyncio.wait_for(courts_done.wait(), _PRELIMINARY_AFTER_SECONDS)
        return
    except TimeoutError:
        # It can time out although the courts have just answered.
        if courts_done.is_set():
            return
    try:
        await on_preliminary(build())
    except Exception as error:
        logger.warning("the preliminary report could not be shown: %s", kind_of(error))


async def _run(
    cui: int,
    lang: Lang,
    deps: Deps,
    on_progress: Callable[[Progress], Awaitable[None]],
    on_preliminary: Callable[[Report], Awaitable[None]] | None,
) -> Report | Refusal:
    start = {"cui": cui, "lang": lang, "results": [], "sentences": [], "problems": [], "attempts": 0}
    state: dict = {"company": None, "results": [], "sentences": [], "summary_failed": False}
    courts_done = asyncio.Event()
    finished: set[str] = set()
    preliminary: asyncio.Task | None = None
    with _without_tracing():
        stream = build_graph(deps, courts_done).astream(
            start, stream_mode=["updates", "custom"], version="v2", subgraphs=True
        )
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
                    # What a graph inside the graph has done comes again as the update of its node.
                    if part["ns"]:
                        continue
                    for node, update in part["data"].items():
                        finished.add(node)
                        results = state["results"] + update.get("results", [])
                        state |= update | {"results": results}
                    if (
                        on_preliminary
                        and preliminary is None
                        and not courts_done.is_set()
                        and finished.issuperset(set(FETCHING) - {"courts"})
                    ):
                        show = _show_preliminary(
                            courts_done, partial(_without_courts, state, lang, deps), on_preliminary
                        )
                        # A slow `on_progress` holds up this loop and so the start of the wait. It is let be.
                        preliminary = asyncio.create_task(show)
        except NodeCancelledError:
            # A node raised CancelledError itself, which LangGraph turns into an error of its own.
            raise asyncio.CancelledError from None
        finally:
            # Not waited for, however slow it is: the final report must not be held up, nor be shown before it.
            if preliminary:
                preliminary.cancel()
                await asyncio.wait([preliminary])

    company = state["company"]
    if company is None:
        return Refusal(reason="not_found" if state["results"][0].status == "not_found" else "unavailable")
    if not company.is_legal_entity:
        return Refusal(reason="not_legal_entity")
    results = _results(state)
    return Report(
        company=company,
        results=results,
        flags=state["flags"],
        risk=assess(results, state["flags"], deps.today()),
        sentences=state["summary"],
        created_at=deps.now(),
        summary_failed=state["summary_failed"],
        comparison=state["comparison"],
    )


async def build_report(
    cui: int,
    lang: Lang,
    deps: Deps,
    on_progress: Callable[[Progress], Awaitable[None]],
    force: bool = False,
    on_preliminary: Callable[[Report], Awaitable[None]] | None = None,
) -> Report | Refusal:
    """Return the report on the company, or why there is none.

    A report that is still fresh is returned from the cache, without progress events, unless `force` is true.
    Every other call counts towards the daily limit.

    If the courts are much slower than the rest, `on_preliminary` gets the report without them first. It is not stored,
    and the call is cancelled if it is still running when the final report is ready: what it has sent off and must not
    be overtaken, it has to shield.
    """
    if not force:
        cached = await _stored(deps.pool, cui, lang)
        if cached and _is_fresh(cached, deps):
            return cached
    if not await db.count_check(deps.pool, deps.today(), deps.settings.daily_reports_total):
        return Refusal(reason="daily_limit")
    outcome = await _run(cui, lang, deps, on_progress, on_preliminary)
    if isinstance(outcome, Report):
        try:
            await db.save_report(deps.pool, cui, lang, outcome.model_dump_json(), outcome.created_at)
        except Exception as error:
            # The report is finished: losing the cache entry must not lose it.
            logger.error("the report could not be saved: %s", kind_of(error))
    return outcome
