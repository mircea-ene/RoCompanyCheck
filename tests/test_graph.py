import asyncio
from pathlib import Path

from facts import HEALTHY_YEAR, financials
from fakes import CUI

from company_check import graph, report
from company_check.models import Older

DOCUMENT = Path(__file__).parent.parent / "docs" / "graph.md"


def test_the_diagram_in_the_docs_is_the_graph():
    assert DOCUMENT.read_text() == graph.mermaid_document(), "run: company-check graph > docs/graph.md"


def test_the_diagram_shows_the_branches_and_the_repair():
    document = graph.mermaid_document()

    for edge in ("company -.-> courts", "company -.-> __end__", "verify -.-> summarize", "compose --> __end__"):
        assert edge in document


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
