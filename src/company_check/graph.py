"""The LangGraph workflow of one check: the sources, the flags and the verified summary."""

import asyncio
import logging
import operator
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Annotated, NamedTuple, TypedDict, cast
from zoneinfo import ZoneInfo

import asyncpg
import httpx
from anthropic import AsyncAnthropicBedrock
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from company_check.config import Settings
from company_check.db import create_pool, init_schema
from company_check.logs import kind_of
from company_check.models import Company, Comparison, Flag, Representatives, Sentence, SourceResult
from company_check.presentation import OlderOnly, older_only, status_of
from company_check.rules import checked_balance_years, evaluate, facts_by_id
from company_check.sources import anaf, balances, courts, funds, onrc, sanctions, seap, ted, vies
from company_check.summary import SummaryUnavailable, TooFewFigures, summarize, template_summary, verify
from company_check.texts import Lang

# The nodes that run at the same time, once the company is known. "figures" is the balance sheets and their summary.
FETCHING = ("figures", "courts", "registry", "vies", "contracts", "tenders", "eu_funds", "sanctions", "industry")
# The first summary and one repair.
_ATTEMPTS = 2
# The comparison with the industry is optional, and must not hold up a report.
_INDUSTRY_TIMEOUT_SECONDS = 5

logger = logging.getLogger(__name__)


def bucharest_today() -> date:
    return datetime.now(ZoneInfo("Europe/Bucharest")).date()


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Deps:
    http: httpx.AsyncClient
    pool: asyncpg.Pool
    claude: AsyncAnthropicBedrock
    settings: Settings
    # The date in Romania, and the time.
    today: Callable[[], date] = bucharest_today
    now: Callable[[], datetime] = _utc_now


@asynccontextmanager
async def open_deps(settings: Settings | None = None) -> AsyncIterator[Deps]:
    """The real dependencies, with the tables created. Everything is closed at the end."""
    settings = settings or Settings()
    claude = AsyncAnthropicBedrock(aws_profile=settings.aws_profile, aws_region=settings.aws_region, max_retries=1)
    async with httpx.AsyncClient() as http, claude:
        pool = await create_pool(settings)
        try:
            await init_schema(pool)
            yield Deps(http=http, pool=pool, claude=claude, settings=settings)
        finally:
            await pool.close()


class Progress(NamedTuple):
    """A source has finished."""

    source: str
    # As in `presentation.status_of`.
    status: str
    # As in `presentation.older_only`.
    older: OlderOnly | None = None


class CheckState(TypedDict):
    cui: int
    lang: Lang
    company: Company | None
    # How the company compares with its industry. Not a source: no rule and no summary reads it.
    comparison: Comparison
    results: Annotated[list[SourceResult], operator.add]
    flags: list[Flag]
    # What Claude last wrote, not yet checked.
    drafts: list[str]
    # What passed the check, in the better of the rounds.
    sentences: list[Sentence]
    problems: list[str]
    attempts: int
    # A request to Claude gave nothing usable.
    summary_failed: bool
    # The whole summary, as shown.
    summary: list[Sentence]


class _FiguresInput(TypedDict):
    """What the branch of the figures starts from. Not the results: it would give them back a second time."""

    cui: int
    lang: Lang
    sentences: list[Sentence]
    problems: list[str]
    attempts: int


class _FiguresOutput(TypedDict):
    results: list[SourceResult]
    sentences: list[Sentence]
    summary_failed: bool


async def _checked[T](source: str, fetch: Awaitable[T], failed: Callable[[SourceResult], T]) -> T:
    """The fetchers report their own failures. Anything they let through fails this source, not the whole check."""
    try:
        return await fetch
    except Exception as error:
        logger.error("%s check failed: %s", source, kind_of(error))
        return failed(SourceResult(source=source, status="failed", facts=[]))


def _finished(result: SourceResult, older: OlderOnly | None = None) -> dict:
    get_stream_writer()(Progress(result.source, status_of(result), older))
    return {"results": [result]}


def build_graph(deps: Deps, courts_done: asyncio.Event | None = None) -> CompiledStateGraph:
    """The compiled workflow of one check.

    Run it only through `report.build_report`, which keeps LangSmith tracing off. Invoked directly, it is traced
    whenever the environment or a LangChain context asks for that, which would send report data to a third party.

    `courts_done` is set once the courts have answered.
    """

    async def company(state: CheckState) -> dict:
        found, result = await _checked(
            "anaf_company", anaf.fetch_company(deps.http, state["cui"]), lambda failed: (None, failed)
        )
        return {"company": found} | _finished(result)

    def after_company(state: CheckState) -> list[str] | str:
        if state["company"] is None or not state["company"].is_legal_entity:
            return END
        return list(FETCHING)

    async def source(name: str, fetch: Awaitable[SourceResult]) -> dict:
        return _finished(await _checked(name, fetch, lambda failed: failed))

    async def financials(state: CheckState) -> dict:
        years = checked_balance_years(deps.today())
        fetch = anaf.fetch_financials(deps.http, state["cui"], years)
        live = asyncio.create_task(_checked("anaf_financials", fetch, lambda failed: failed))
        # The older years are for the user only, and are there also when the live ones failed.
        history = balances.fetch_older(deps.pool, deps.http, state["cui"], years[0], after=live)
        result, older = await asyncio.gather(live, history)
        result = result.model_copy(update={"older": older})
        return _finished(result, older_only(result, deps.today()))

    async def court_cases(state: CheckState) -> dict:
        update = await source("courts", courts.fetch_cases(deps.http, state["company"].name))
        if courts_done:
            courts_done.set()
        return update

    async def registry(state: CheckState) -> dict:
        async def fetch() -> SourceResult:
            result = await onrc.fetch_status(deps.pool, state["cui"])
            try:
                representatives = await onrc.fetch_representatives(deps.pool, state["cui"])
                representatives = representatives or Representatives(status="not_imported")
            except Exception as error:
                # Only the kind of error: its text may quote names. The statuses are good without them.
                logger.error("the representatives could not be read: %s", kind_of(error))
                representatives = Representatives(status="failed")
            return result.model_copy(update={"representatives": representatives})

        return await source("registry", fetch())

    async def vat_number(state: CheckState) -> dict:
        return await source("vies", vies.fetch_vat(deps.http, state["cui"]))

    async def public_contracts(state: CheckState) -> dict:
        return await source("contracts", seap.fetch_contracts(deps.pool, state["cui"], deps.today()))

    async def eu_tenders(state: CheckState) -> dict:
        return await source("tenders", ted.fetch_tenders(deps.http, state["cui"]))

    async def eu_projects(state: CheckState) -> dict:
        return await source("eu_funds", funds.fetch_projects(deps.pool, state["cui"], state["company"].name))

    async def sanctions_list(state: CheckState) -> dict:
        return await source("sanctions", sanctions.fetch_match(deps.pool, state["company"].name, deps.now()))

    async def compare(state: CheckState) -> dict:
        try:
            async with asyncio.timeout(_INDUSTRY_TIMEOUT_SECONDS):
                if found := await balances.fetch_industry(deps.pool, state["cui"]):
                    comparison = Comparison(status="ok", industry=found)
                else:
                    imported = await balances.has_industries(deps.pool)
                    comparison = Comparison(status="not_listed" if imported else "not_imported")
        except Exception as error:
            logger.error("the industry could not be compared: %s", kind_of(error))
            comparison = Comparison(status="failed")
        return {"comparison": comparison}

    def flags(state: CheckState) -> dict:
        return {"flags": evaluate(state["results"], deps.today())}

    async def ask_claude(state: CheckState) -> dict:
        failed = False
        try:
            drafts = await summarize(
                deps.claude,
                list(facts_by_id(state["results"]).values()),
                state["lang"],
                state["problems"],
                model=deps.settings.claude_model,
            )
        except TooFewFigures:
            drafts = []
        except SummaryUnavailable as error:
            logger.warning("no summary from Claude: %s", error)
            drafts, failed = [], True
        return {"drafts": drafts, "attempts": state["attempts"] + 1, "summary_failed": failed}

    def after_summarize(state: CheckState) -> str:
        return "verify" if state["drafts"] else "compose"

    def check_drafts(state: CheckState) -> dict:
        kept, problems = verify(state["drafts"], list(facts_by_id(state["results"]).values()), state["lang"])
        if len(state["sentences"]) > len(kept):
            kept = state["sentences"]
        return {"sentences": kept, "problems": problems}

    def after_verify(state: CheckState) -> str:
        return "summarize" if state["problems"] and state["attempts"] < _ATTEMPTS else "compose"

    def compose(state: CheckState) -> dict:
        return {"summary": template_summary(state["results"], state["flags"], state["lang"], state["sentences"])}

    # A graph of its own, so that the summary does not wait for the other sources.
    figures = StateGraph(CheckState, input_schema=_FiguresInput, output_schema=_FiguresOutput)
    for name, node in (("financials", financials), ("summarize", ask_claude), ("verify", check_drafts)):
        figures.add_node(name, node)
    figures.add_edge(START, "financials")
    figures.add_edge("financials", "summarize")
    figures.add_conditional_edges("summarize", after_summarize, {"verify": "verify", "compose": END})
    figures.add_conditional_edges("verify", after_verify, {"summarize": "summarize", "compose": END})

    builder = StateGraph(CheckState)
    for name, node in (
        ("company", company),
        ("figures", figures.compile()),
        ("courts", court_cases),
        ("registry", registry),
        ("vies", vat_number),
        ("contracts", public_contracts),
        ("tenders", eu_tenders),
        ("eu_funds", eu_projects),
        ("sanctions", sanctions_list),
        ("industry", compare),
        ("flags", flags),
        ("compose", compose),
    ):
        builder.add_node(name, node)
    builder.add_edge(START, "company")
    builder.add_conditional_edges("company", after_company, [*FETCHING, END])
    builder.add_edge(list(FETCHING), "flags")
    builder.add_edge("flags", "compose")
    builder.add_edge("compose", END)
    return builder.compile()


def mermaid_document() -> str:
    """The text of docs/graph.md, drawn from the compiled graph without any network access."""
    # Drawing runs no node, so the graph needs no dependencies.
    diagram = build_graph(cast(Deps, None)).get_graph(xray=True).draw_mermaid()
    return (
        "# The check workflow\n\n"
        "Generated from the code. To update it: `company-check graph > docs/graph.md`.\n\n"
        f"```mermaid\n{diagram.rstrip()}\n```\n"
    )
