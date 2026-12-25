import asyncio
from pathlib import Path

import pytest
from facts import HEALTHY_YEAR, financials
from fakes import CUI

from company_check import graph, report
from company_check.models import Older
from company_check.sources import balances

DOCUMENT = Path(__file__).parent.parent / "docs" / "graph.md"


def test_the_diagram_in_the_docs_is_the_graph():
    assert DOCUMENT.read_text() == graph.mermaid_document(), "run: company-check graph > docs/graph.md"


def test_the_diagram_shows_the_branches_and_the_repair():
    document = graph.mermaid_document()

    for edge in ("company -.-> courts", "company -.-> __end__", "compose --> __end__"):
        assert edge in document
    # The summary is in the branch of the balance sheets, which does not wait for the other sources.
    assert "subgraph figures" in document and "verify -.-> summarize" in document.replace("figures\\3a", "")


# The one that the fake replaces.
FETCH_OLDER = balances.fetch_older

# A loss and negative equity, which would each raise a flag in a recent year.
BAD_YEAR = HEALTHY_YEAR | {"net_profit": 0, "net_loss": 77_777, "total_equity": -88_888}


async def checked(deps, sources):
    """A report on a company with a bad year long ago."""
    sources.older = Older(facts=financials({2015: BAD_YEAR}).facts, since=2008)
    return await checked_report(deps)


async def checked_report(deps):
    async def on_progress(event):
        pass

    return await report.build_report(CUI, "en", deps, on_progress)


async def test_the_flags_ignore_older_years(deps, sources):
    assert (await checked(deps, sources)).flags == []


async def test_claude_does_not_get_older_years(deps, sources, claude):
    await checked(deps, sources)

    (request,) = claude.requests
    for figure in ("2015", "77777", "77,777", "88888", "88,888"):
        assert figure not in str(request["messages"])


async def test_the_older_years_wait_for_the_live_ones(deps, sources, monkeypatch):
    done = []

    async def slow():
        await asyncio.sleep(0.1)
        done.append("live")

    async def fetch_older(pool, client, cui, before, after):
        await after
        done.append("older")
        return Older(facts=[], since=2008)

    sources.behaviour["anaf_financials"] = slow
    monkeypatch.setattr(graph.balances, "fetch_older", fetch_older)

    await checked_report(deps)

    assert done == ["live", "older"]


async def test_the_progress_does_not_call_older_balance_sheets_no_data(deps, sources):
    sources.results["anaf_financials"] = financials({})
    sources.older = Older(facts=financials({2019: HEALTHY_YEAR}).facts, since=2008)
    events = []

    async def on_progress(event):
        events.append(event)

    await report.build_report(CUI, "en", deps, on_progress)

    (event,) = [event for event in events if event.source == "anaf_financials"]
    assert (event.status, event.older) == ("not_found", (2023, 2025, 2019))


def real_fetch_older(monkeypatch, sources, hangs: str) -> tuple[asyncio.Event, list[str]]:
    """The real `fetch_older`, with an ANAF that never answers for the "live" or the "older" years.

    Returns an event set once it hangs, and the parts that were cancelled.
    """
    hanging, cancelled = asyncio.Event(), []

    async def fetch_financials(client, cui, years):
        part = "older" if len(years) == 1 else "live"
        if part == hangs:
            hanging.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(part)
                raise
        return await sources.fetch_financials(client, cui, years)

    async def fetch_older(pool, client, cui, before, after):
        try:
            return await FETCH_OLDER(pool, client, cui, before, after)
        except asyncio.CancelledError:
            cancelled.append("fetch_older")
            raise

    monkeypatch.setattr(graph.anaf, "fetch_financials", fetch_financials)
    monkeypatch.setattr(graph.balances, "fetch_older", fetch_older)
    return hanging, cancelled


async def test_a_report_is_finished_when_anaf_hangs_for_the_older_years(deps, sources, monkeypatch):
    monkeypatch.setattr(balances, "LIVE_TIMEOUT_SECONDS", 0.2)
    real_fetch_older(monkeypatch, sources, "older")

    found = await asyncio.wait_for(checked_report(deps), 10)

    sheets = found.result("anaf_financials")
    assert sheets.status == "ok" and sheets.facts
    # Nothing is imported, and no year asked from ANAF was answered.
    assert sheets.older.missing == list(range(2008, 2023))


@pytest.mark.parametrize("hangs", ["live", "older"])
async def test_a_cancelled_check_cancels_both_parts_of_the_balance_sheets(deps, sources, monkeypatch, hangs):
    hanging, cancelled = real_fetch_older(monkeypatch, sources, hangs)
    task = asyncio.create_task(checked_report(deps))
    await asyncio.wait_for(hanging.wait(), 5)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.1)
    assert sorted(cancelled) == sorted(["fetch_older", hangs])
