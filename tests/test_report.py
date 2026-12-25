import asyncio
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import asyncpg
import httpx
import pytest
from facts import (
    CREDITOR,
    HEALTHY_YEAR,
    MORE_FIGURES,
    PERSON,
    SUING,
    SUING_PERSON,
    TODAY,
    award,
    company,
    contracts,
    courts,
    detailed_courts,
    eu_award,
    eu_funds,
    financials,
    project,
    registry,
    represented,
    sanctions,
    tenders,
    vies,
    won,
)
from fakes import CUI, NOW, RISE, settings
from langchain_core.tracers.context import tracing_v2_enabled
from langchain_core.tracers.langchain import LangChainTracer
from langsmith import utils as langsmith_utils

from company_check import graph, models, report
from company_check.models import Company, Older, Refusal, Report, SourceResult
from company_check.summary import SummaryUnavailable
from company_check.texts import TEXTS

SOURCES = [
    "anaf_company",
    "anaf_financials",
    "courts",
    "registry",
    "vies",
    "contracts",
    "tenders",
    "eu_funds",
    "sanctions",
]
EQUITY = "Total equity was {anaf_financials.total_equity.2025}."
DEBT = "Total debt was {anaf_financials.total_debt.2025}."
BAD = "The company is excellent."
RISE_SHOWN = "Net revenue rose from 1,000,000 lei (2024) to 1,200,000 lei (2025)."
EQUITY_SHOWN = "Total equity was 300,000 lei (2025)."


class FakeSources:
    """Stands in for the fetchers. Set a result, an exception, or a coroutine function to run."""

    def __init__(self):
        self.company = Company(cui=CUI, name="EXEMPLU SRL", reg_no="J40/1/1997", is_legal_entity=True)
        self.results = {
            "anaf_company": company(),
            "anaf_financials": financials({2024: HEALTHY_YEAR, 2025: HEALTHY_YEAR | {"net_revenue": 1_200_000}}),
            "courts": courts(),
            "registry": registry((1048, "funcțiune")),
            "vies": vies(),
            "contracts": contracts(),
            "tenders": tenders(),
            "eu_funds": eu_funds(),
            "sanctions": sanctions(),
        }
        # The balance sheets of the older years.
        self.older = Older(facts=[], since=2008)
        self.behaviour = {}
        self.calls = []

    async def _fetch(self, source, *args):
        self.calls.append((source, *args))
        if behaviour := self.behaviour.get(source):
            await behaviour()
        return self.results[source]

    async def fetch_company(self, client, cui):
        result = await self._fetch("anaf_company", cui)
        return (self.company if result.status == "ok" else None), result

    async def fetch_financials(self, client, cui, years):
        return await self._fetch("anaf_financials", cui, years)

    async def fetch_cases(self, client, name):
        return await self._fetch("courts", name)

    async def fetch_status(self, pool, cui):
        return await self._fetch("registry", cui)

    async def fetch_vat(self, client, cui):
        return await self._fetch("vies", cui)

    async def fetch_contracts(self, pool, cui, today):
        return await self._fetch("contracts", cui, today)

    async def fetch_tenders(self, client, cui):
        return await self._fetch("tenders", cui)

    async def fetch_projects(self, pool, cui, name):
        return await self._fetch("eu_funds", cui, name)

    async def fetch_match(self, pool, name, now):
        return await self._fetch("sanctions", name, now)

    async def fetch_older(self, pool, client, cui, before, after=None):
        self.older_before = before
        return self.older

    async def fetch_representatives(self, pool, cui):
        return represented()

    # The comparison with the industry is not a source, and its lookup is not recorded.
    async def fetch_industry(self, pool, cui):
        return None

    async def has_industries(self, pool):
        return False

    def called(self):
        return [call[0] for call in self.calls]


class FakeClaude:
    """Answers each request with the next of `answers`: sentences, or an exception."""

    def __init__(self):
        self.answers = [[RISE]]
        self.requests = []
        self.messages = self

    async def parse(self, **request):
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(stop_reason="end_turn", parsed_output=SimpleNamespace(sentences=answer))


@pytest.fixture
def sources(monkeypatch):
    sources = FakeSources()
    monkeypatch.setattr(graph.anaf, "fetch_company", sources.fetch_company)
    monkeypatch.setattr(graph.anaf, "fetch_financials", sources.fetch_financials)
    monkeypatch.setattr(graph.balances, "fetch_older", sources.fetch_older)
    monkeypatch.setattr(graph.balances, "fetch_industry", sources.fetch_industry)
    monkeypatch.setattr(graph.balances, "has_industries", sources.has_industries)
    monkeypatch.setattr(graph.courts, "fetch_cases", sources.fetch_cases)
    monkeypatch.setattr(graph.onrc, "fetch_status", sources.fetch_status)
    monkeypatch.setattr(graph.vies, "fetch_vat", sources.fetch_vat)
    monkeypatch.setattr(graph.seap, "fetch_contracts", sources.fetch_contracts)
    monkeypatch.setattr(graph.ted, "fetch_tenders", sources.fetch_tenders)
    monkeypatch.setattr(graph.funds, "fetch_projects", sources.fetch_projects)
    monkeypatch.setattr(graph.sanctions, "fetch_match", sources.fetch_match)
    monkeypatch.setattr(graph.onrc, "fetch_representatives", sources.fetch_representatives)
    return sources


@pytest.fixture
def claude():
    return FakeClaude()


class Clock:
    def __init__(self):
        self.now = NOW
        self.today = TODAY


@pytest.fixture
def clock():
    return Clock()


async def build(deps, lang="en", force=False, events=None):
    async def on_progress(event):
        if events is not None:
            events.append((event.source, event.status))

    return await report.build_report(CUI, lang, deps, on_progress, force=force)


def texts(result: Report) -> list[str]:
    return [sentence.text for sentence in result.sentences]


def not_found(source):
    return SourceResult(source=source, status="not_found", facts=[])


def failed(source):
    return SourceResult(source=source, status="failed", facts=[])


# --- The factory ---


async def test_the_real_dependencies_are_built_and_closed(monkeypatch, database_arguments):
    async def create_pool(settings):
        return await asyncpg.create_pool(**database_arguments, min_size=1, max_size=2)

    monkeypatch.setattr(graph, "create_pool", create_pool)

    with pytest.raises(RuntimeError):
        async with graph.open_deps(settings(aws_profile="SomeProfile", aws_region="eu-west-1")) as deps:
            assert (deps.claude.aws_profile, deps.claude.aws_region) == ("SomeProfile", "eu-west-1")
            assert deps.claude.max_retries == 1
            assert await deps.pool.fetchval("SELECT to_regclass('report_cache')::text") == "report_cache"
            raise RuntimeError

    assert deps.http.is_closed
    assert deps.claude.is_closed()
    assert deps.pool.is_closing()


# --- The flow ---


async def test_a_report_has_every_part(deps, sources, claude):
    result = await build(deps)

    assert result.company == sources.company
    assert [r.source for r in result.results] == SOURCES
    assert result.flags == []
    assert result.created_at == NOW
    assert RISE_SHOWN in texts(result)
    assert ("anaf_financials", CUI, [2023, 2024, 2025]) in sources.calls
    assert ("courts", "EXEMPLU SRL") in sources.calls
    assert claude.requests[0]["model"] == deps.settings.claude_model


async def test_flags_reach_the_report(deps, sources):
    sources.results["anaf_company"] = company(inactive=True)

    result = await build(deps)

    assert [flag.code for flag in result.flags] == ["inactive_anaf"]


async def test_financial_years_follow_today(deps, sources, clock):
    clock.today = date(2027, 1, 1)

    await build(deps)

    assert ("anaf_financials", CUI, [2024, 2025, 2026]) in sources.calls


@pytest.mark.parametrize(
    ("result", "reason"),
    [(not_found("anaf_company"), "not_found"), (failed("anaf_company"), "unavailable")],
)
async def test_no_company_data_ends_before_anything_else(deps, sources, claude, pool, result, reason):
    sources.results["anaf_company"] = result
    events = []

    assert await build(deps, events=events) == Refusal(reason=reason)

    assert sources.called() == ["anaf_company"]
    assert claude.requests == []
    assert events == [("anaf_company", result.status)]
    assert await pool.fetchval("SELECT count(*) FROM report_cache") == 0


async def test_a_natural_person_is_refused_and_not_stored(deps, sources, claude, pool):
    sources.company = sources.company.model_copy(update={"is_legal_entity": False})

    assert await build(deps) == Refusal(reason="not_legal_entity")

    assert sources.called() == ["anaf_company"]
    assert claude.requests == []
    assert await pool.fetchval("SELECT count(*) FROM report_cache") == 0


async def test_the_sources_run_at_the_same_time(deps, sources):
    barrier = asyncio.Barrier(len(SOURCES) - 1)
    for source in SOURCES[1:]:
        sources.behaviour[source] = barrier.wait

    assert isinstance(await asyncio.wait_for(build(deps), 5), Report)


async def test_a_failed_source_is_named_in_the_report(deps, sources):
    sources.results["courts"] = failed("courts")

    result = await build(deps)

    assert "These sources could not be checked: court cases." in texts(result)


async def test_an_unexpected_error_fails_only_that_source(deps, sources, caplog):
    async def boom():
        raise KeyError("SECRET NAME")

    sources.behaviour["courts"] = boom

    result = await build(deps)

    assert {r.source: r.status for r in result.results}["courts"] == "failed"
    assert "KeyError" in caplog.text
    assert "SECRET NAME" not in caplog.text


async def test_an_unexpected_error_in_the_company_step_refuses(deps, sources):
    async def boom():
        raise KeyError("x")

    sources.behaviour["anaf_company"] = boom

    assert await build(deps) == Refusal(reason="unavailable")


async def test_cancelling_leaves_no_tasks(deps, sources):
    started, cancelled = asyncio.Barrier(len(SOURCES)), []

    def hang(source):
        async def run():
            await started.wait()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(source)
                raise

        return run

    for source in SOURCES[1:]:
        sources.behaviour[source] = hang(source)
    before = asyncio.all_tasks()
    task = asyncio.create_task(build(deps))
    await asyncio.wait_for(started.wait(), 5)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert sorted(cancelled) == sorted(SOURCES[1:])
    assert asyncio.all_tasks() - before == set()


async def test_a_cancelled_source_cancels_the_check(deps, sources):
    async def cancel():
        raise asyncio.CancelledError

    async def hang():
        await asyncio.Event().wait()

    sources.behaviour |= {"courts": cancel, "registry": hang}
    before = asyncio.all_tasks()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(build(deps), 5)

    assert asyncio.all_tasks() - before == set()


# --- Progress ---


async def test_progress_arrives_once_per_source_as_each_finishes(deps, sources):
    others_reported, events = asyncio.Event(), []

    async def slow():
        # Courts finish only after the others have been reported.
        await others_reported.wait()

    async def on_progress(event):
        events.append((event.source, event.status))
        if len(events) == len(SOURCES) - 1:
            others_reported.set()

    sources.behaviour["courts"] = slow
    sources.results["registry"] = not_found("registry")

    await asyncio.wait_for(report.build_report(CUI, "en", deps, on_progress), 5)

    assert events[0] == ("anaf_company", "ok")
    assert events[-1] == ("courts", "ok")
    assert sorted(events[1:-1]) == [
        ("anaf_financials", "ok"),
        ("contracts", "not_found"),
        ("eu_funds", "not_found"),
        ("registry", "not_found"),
        ("sanctions", "ok"),
        ("tenders", "not_found"),
        ("vies", "ok"),
    ]


async def test_progress_says_what_was_checked_only_in_part(deps, sources):
    sources.results |= {
        "courts": courts(partial=True),
        "tenders": tenders(partial=True, more=True),
        "vies": SourceResult(source="vies", status="failed", facts=[], partial=True),
    }
    events = {}

    async def on_progress(event):
        events[event.source] = event.status

    await report.build_report(CUI, "en", deps, on_progress)

    assert (events["courts"], events["tenders"], events["vies"]) == ("partial", "partial", "failed")


async def test_a_failing_progress_callback_does_not_stop_the_report(deps, caplog):
    async def on_progress(event):
        raise RuntimeError("SECRET NAME")

    assert isinstance(await report.build_report(CUI, "en", deps, on_progress), Report)
    assert "RuntimeError" in caplog.text
    assert "SECRET NAME" not in caplog.text


# --- The summary loop ---


async def test_a_good_first_summary_is_not_repaired(deps, claude):
    await build(deps)

    assert len(claude.requests) == 1


async def test_a_bad_summary_is_repaired_once_with_its_problems(deps, claude):
    claude.answers = [[BAD], [RISE]]

    result = await build(deps)

    assert len(claude.requests) == 2
    assert BAD in claude.requests[1]["messages"][0]["content"]
    assert RISE_SHOWN in texts(result)


async def test_a_second_failure_keeps_what_was_supported(deps, claude):
    claude.answers = [[RISE, EQUITY, BAD], [DEBT, BAD], [RISE]]

    result = await build(deps)

    assert len(claude.requests) == 2
    assert texts(result)[-2:] == [RISE_SHOWN, EQUITY_SHOWN]


async def test_a_claude_error_in_the_repair_keeps_the_first_sentences(deps, claude):
    claude.answers = [[RISE, BAD], SummaryUnavailable("down")]

    result = await build(deps)

    assert texts(result)[-1] == RISE_SHOWN


@pytest.mark.parametrize("answers", [[[BAD], [BAD]], [TimeoutError()]])
async def test_without_a_supported_sentence_code_writes_the_figures(deps, claude, answers):
    requests = len(answers)
    claude.answers = answers

    result = await build(deps)

    assert len(claude.requests) == requests
    assert "Net revenue was 1,200,000 lei (2025)." in texts(result)


async def test_too_few_figures_need_no_claude(deps, sources, claude):
    sources.results["anaf_financials"] = not_found("anaf_financials")

    result = await build(deps)

    assert claude.requests == []
    assert result.sentences


# --- Cache and daily limit ---


async def test_a_second_request_within_a_day_skips_the_graph(deps, sources, claude, clock):
    first = await build(deps)
    sources.calls.clear()
    clock.now += timedelta(hours=23, minutes=59)
    events = []

    assert await build(deps, events=events) == first

    assert sources.calls == []
    assert len(claude.requests) == 1
    assert events == []
    assert await report.load_latest(deps.pool, CUI, "en") == first


async def test_the_cache_is_per_language(deps, sources, claude):
    claude.answers = [[RISE], []]
    await build(deps, "en")
    sources.calls.clear()

    await build(deps, "ro")

    assert sources.calls


@pytest.mark.parametrize(
    ("result", "minutes", "cached"),
    [
        (failed("courts"), 14, True),
        (failed("courts"), 15, False),
        (not_found("courts"), 24 * 60 - 1, True),
        (courts(), 24 * 60, False),
    ],
)
async def test_how_long_a_report_is_reused(deps, sources, claude, clock, result, minutes, cached):
    sources.results["courts"] = result
    claude.answers = [[RISE], [RISE]]
    await build(deps)
    sources.calls.clear()
    clock.now += timedelta(minutes=minutes)

    await build(deps)

    assert (not sources.calls) == cached


async def test_force_checks_again_and_saves(deps, claude, clock):
    claude.answers = [[RISE], [EQUITY]]
    await build(deps)
    clock.now += timedelta(minutes=1)

    forced = await build(deps, force=True)

    assert forced.created_at == clock.now
    assert await build(deps) == forced


async def test_an_old_report_is_still_the_latest(deps, clock):
    first = await build(deps)
    clock.now += timedelta(days=30)

    assert await report.load_latest(deps.pool, CUI, "en") == first
    assert await report.load_latest(deps.pool, CUI, "ro") is None


async def test_a_stored_report_that_no_longer_parses_is_ignored(deps, sources):
    await build(deps)
    await deps.pool.execute("""UPDATE report_cache SET report = '{"old": "shape"}'""")
    sources.calls.clear()
    deps.claude.answers = [[RISE]]

    assert await report.load_latest(deps.pool, CUI, "en") is None
    assert isinstance(await build(deps), Report)
    assert sources.calls


async def test_the_daily_limit_counts_new_checks_only(deps, sources, claude, clock, pool):
    deps = replace(deps, settings=settings(daily_reports_total=2))
    claude.answers = [[RISE]] * 3
    await build(deps)
    await build(deps)  # cached: not counted
    await build(deps, force=True)
    sources.calls.clear()

    assert await build(deps, force=True) == Refusal(reason="daily_limit")
    assert sources.calls == []
    assert isinstance(await build(deps), Report)

    clock.today += timedelta(days=1)
    assert isinstance(await build(deps, force=True), Report)


async def test_the_daily_limit_holds_for_checks_at_the_same_time(deps, claude):
    deps = replace(deps, settings=settings(daily_reports_total=3))
    claude.answers = [[RISE]] * 8

    results = await asyncio.gather(*(build(deps, force=True) for _ in range(8)))

    assert sum(isinstance(result, Report) for result in results) == 3


# --- Tracing and the diagram ---


@pytest.mark.parametrize(
    "variables",
    [
        {"LANGSMITH_TRACING": "true", "LANGSMITH_TRACING_V2": "true"},
        {"LANGCHAIN_TRACING_V2": "true"},
        {"LANGCHAIN_TRACING": "true"},
        {"LANGCHAIN_HANDLER": "langchain"},
    ],
)
async def test_nothing_is_traced_whatever_the_environment_says(deps, monkeypatch, variables):
    traced = []
    monkeypatch.setattr(LangChainTracer, "__init__", lambda self, *a, **k: traced.append(1))
    monkeypatch.setenv("LANGSMITH_API_KEY", "test")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "http://127.0.0.1:9")
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    langsmith_utils.get_env_var.cache_clear()
    try:
        assert isinstance(await build(deps), Report)
    finally:
        monkeypatch.undo()
        langsmith_utils.get_env_var.cache_clear()

    assert traced == []


async def test_nothing_is_traced_inside_a_langchain_tracing_context(deps, monkeypatch):
    started = []
    monkeypatch.setattr(LangChainTracer, "_start_trace", lambda self, run: started.append(run.name))
    monkeypatch.setenv("LANGSMITH_API_KEY", "test")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "http://127.0.0.1:9")

    with tracing_v2_enabled(client=MagicMock()):
        assert isinstance(await build(deps), Report)

    assert started == []


# --- Cancelling, saving, and the clock ---


async def test_cancelling_during_a_progress_callback_leaves_no_tasks(deps, sources):
    in_callback, running, cancelled = asyncio.Event(), asyncio.Event(), []

    async def hang():
        running.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append("courts")
            raise

    async def on_progress(event):
        if event.source == "registry":
            await running.wait()
            in_callback.set()
            await asyncio.Event().wait()

    sources.behaviour["courts"] = hang
    before = asyncio.all_tasks()
    task = asyncio.create_task(report.build_report(CUI, "en", deps, on_progress))
    await asyncio.wait_for(in_callback.wait(), 5)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cancelled == ["courts"]
    assert asyncio.all_tasks() - before == set()


async def test_a_report_that_cannot_be_saved_is_still_returned(deps, monkeypatch, caplog):
    async def save_report(*args):
        raise OSError("SECRET NAME")

    monkeypatch.setattr(report.db, "save_report", save_report)

    assert isinstance(await build(deps), Report)
    assert "OSError" in caplog.text
    assert "SECRET NAME" not in caplog.text


def test_the_default_date_is_the_romanian_one(monkeypatch):
    class LateEvening(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 31, 22, 30, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(graph, "datetime", LateEvening)

    assert graph.Deps(http=None, pool=None, claude=None, settings=None).today() == date(2027, 1, 1)


async def test_the_factory_cleans_up_when_the_tables_cannot_be_created(monkeypatch, database_arguments):
    created = {}

    async def create_pool(settings):
        created["pool"] = await asyncpg.create_pool(**database_arguments, min_size=1, max_size=2)
        return created["pool"]

    async def init_schema(pool):
        raise OSError("no tables")

    class Http(httpx.AsyncClient):
        async def __aexit__(self, *error):
            created["http_closed"] = True
            await super().__aexit__(*error)

    class Claude(graph.AsyncAnthropicBedrock):
        async def __aexit__(self, *error):
            created["claude_closed"] = True
            await super().__aexit__(*error)

    monkeypatch.setattr(graph, "create_pool", create_pool)
    monkeypatch.setattr(graph, "init_schema", init_schema)
    monkeypatch.setattr(graph.httpx, "AsyncClient", Http)
    monkeypatch.setattr(graph, "AsyncAnthropicBedrock", Claude)

    with pytest.raises(OSError):
        async with graph.open_deps(settings()):
            pytest.fail("there is nothing to use")

    assert created["pool"].is_closing()
    assert created["http_closed"] and created["claude_closed"]


# --- How long a report is reused ---


@pytest.mark.parametrize(
    ("courts_result", "other", "minutes", "cached"),
    [
        (courts(partial=True), None, 6 * 60 - 1, True),
        (courts(partial=True), None, 6 * 60, False),
        (courts(partial=True), failed("registry"), 15, False),
        # A free service that is often busy must not cause paid checks.
        (courts(), failed("vies"), 6 * 60 - 1, True),
        (courts(), failed("vies"), 6 * 60, False),
        (courts(partial=True), failed("vies"), 6 * 60 - 1, True),
        (failed("courts"), failed("vies"), 15, False),
        (courts(), failed("contracts"), 6 * 60 - 1, True),
        # Only an import can fill the gaps of what is imported, and not another check.
        (courts(), contracts(("2026-Q3",)), 23 * 60, True),
        (courts(), eu_funds(missing=["POR"]), 23 * 60, True),
        (courts(), eu_funds(unclear=2), 23 * 60, True),
        (courts(), eu_funds(unlisted=True), 23 * 60, True),
        (courts(), eu_funds(unclear=2), 24 * 60, False),
        (courts(), sanctions(partial=True), 23 * 60, True),
        (courts(), failed("sanctions"), 6 * 60, False),
        (courts(partial=True), eu_funds(unclear=2), 6 * 60, False),
        (courts(), failed("contracts"), 6 * 60, False),
        (courts(), tenders(partial=True, more=True), 6 * 60, False),
        (courts(), failed("eu_funds"), 6 * 60, False),
        (courts(), failed("tenders"), 6 * 60 - 1, True),
        (courts(), failed("eu_funds"), 6 * 60 - 1, True),
        (courts(partial=True), financials({2025: HEALTHY_YEAR}, partial=True), 15, False),
    ],
)
async def test_how_long_a_partial_report_is_reused(deps, sources, claude, clock, courts_result, other, minutes, cached):
    sources.results["courts"] = courts_result
    if other:
        sources.results[other.source] = other
    claude.answers = [[RISE], [RISE]]
    await build(deps)
    sources.calls.clear()
    clock.now += timedelta(minutes=minutes)

    await build(deps)

    assert (not sources.calls) == cached


@pytest.mark.parametrize(
    "answers", [[SummaryUnavailable("down")], [TimeoutError()], [[RISE, BAD], SummaryUnavailable("down")]]
)
async def test_a_report_without_claude_is_reused_only_briefly(deps, sources, claude, clock, answers):
    claude.answers = [*answers, [RISE]]
    first = await build(deps)
    sources.calls.clear()
    clock.now += timedelta(minutes=14)
    assert await build(deps) == first
    clock.now += timedelta(minutes=1)

    await build(deps)

    assert sources.calls


@pytest.mark.parametrize("figures", [False, True])
async def test_a_report_that_needed_no_claude_or_rejected_it_is_reused_all_day(deps, sources, claude, clock, figures):
    if not figures:
        sources.results["anaf_financials"] = not_found("anaf_financials")
    claude.answers = [[BAD], [BAD]]
    first = await build(deps)
    clock.now += timedelta(hours=23)

    assert await build(deps) == first


async def test_the_201st_new_report_of_a_day_is_blocked(deps, claude, pool):
    claude.answers = [[RISE]]
    await pool.execute("INSERT INTO daily_checks VALUES ($1, 199)", TODAY)

    assert isinstance(await build(deps, force=True), Report)
    assert await build(deps, force=True) == Refusal(reason="daily_limit")


# --- The details, which are for the user only ---


@pytest.fixture
def represent(monkeypatch):
    """Let the registry know these representatives, or fail."""

    def use(answer):
        async def fetch_representatives(pool, cui):
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(graph.onrc, "fetch_representatives", fetch_representatives)

    return use


def registry_of(built: Report) -> SourceResult:
    return next(result for result in built.results if result.source == "registry")


async def test_nothing_of_the_details_reaches_claude(deps, sources, claude, represent):
    represent(represented())
    more = HEALTHY_YEAR | MORE_FIGURES
    sources.results["courts"] = detailed_courts()
    sources.results["anaf_financials"] = financials({2024: more, 2025: more | {"net_revenue": 1_200_000}})
    # A first answer that is refused is repeated with its problems.
    claude.answers = [[BAD], [RISE]]

    built = await build(deps)

    stored = built.model_dump_json()
    assert all(name in stored for name in (SUING, SUING_PERSON, CREDITOR, PERSON))
    assert len(claude.requests) == 2
    asked = repr(claude.requests)
    assert "net_revenue" in asked
    names = [SUING, *SUING_PERSON.split(), CREDITOR, *PERSON.split(), "administrator", "Litigii"]
    figures = [form for value in MORE_FIGURES.values() for form in (str(value), f"{value:,}")]
    for secret in (*names, *MORE_FIGURES, *figures):
        assert secret not in asked, secret


async def test_the_details_are_stored_with_the_report(deps, sources, represent):
    represent(represented())
    sources.results["courts"] = detailed_courts()

    built = await build(deps)

    assert await report.load_latest(deps.pool, CUI, "en") == built
    assert registry_of(built).representatives == represented()


async def test_representatives_that_cannot_be_read_do_not_cost_the_statuses(deps, clock, represent, sources, caplog):
    represent(OSError(f"the row of {PERSON}"))

    built = await build(deps)

    assert (registry_of(built).status, registry_of(built).representatives.status) == ("ok", "failed")
    assert "OSError" in caplog.text and PERSON not in caplog.text
    # Like every failure, it is tried again soon.
    clock.now += timedelta(minutes=15)
    sources.calls.clear()
    await build(deps)
    assert sources.calls


@pytest.mark.parametrize("missing", [{"overview", "representatives"}, {"overview": {"creditors"}}])
async def test_a_report_from_before_the_details_still_loads_but_is_made_again(deps, sources, claude, missing):
    claude.answers = [[RISE], [RISE]]
    built = await build(deps)
    old = built.model_dump_json(exclude={"results": {"__all__": missing}})
    await deps.pool.execute("UPDATE report_cache SET report = $1", old)
    assert (await report.load_latest(deps.pool, CUI, "en")).company == built.company
    sources.calls.clear()

    again = await build(deps)

    assert sources.calls
    assert again.results[2].overview.creditors == []


async def test_representatives_that_were_never_imported(deps, sources, claude, clock, represent):
    represent(None)
    claude.answers = [[RISE], [RISE]]
    assert registry_of(await build(deps)).representatives.status == "not_imported"

    # An import may be about to finish, so this is not reused for long.
    clock.now += timedelta(minutes=15)
    sources.calls.clear()
    await build(deps)
    assert sources.calls


# --- Sources that came later ---


@pytest.mark.parametrize("source", models.SOURCES[len(models.WATCHED_SOURCES) :])
async def test_a_stored_report_that_lacks_a_source_still_loads_but_is_made_again(deps, sources, claude, source):
    claude.answers = [[RISE], [RISE]]
    built = await build(deps)
    old = built.model_copy(update={"results": [r for r in built.results if r.source != source]})
    await deps.pool.execute("UPDATE report_cache SET report = $1", old.model_dump_json())
    stored = await report.load_latest(deps.pool, CUI, "en")
    assert stored.result(source) is None and stored.result("courts") == built.result("courts")
    sources.calls.clear()

    again = await build(deps)

    assert sources.calls and again.result(source) == built.result(source)


async def test_a_busy_vies_is_a_gap_and_not_an_answer(deps, sources):
    sources.results["vies"] = failed("vies")

    built = await build(deps)

    said = " ".join(sentence.text for sentence in built.sentences)
    assert "These sources could not be checked: VAT number in VIES." in said
    assert "None of the automatic checks raised a flag." not in said
    assert built.flags == []


async def test_an_invalid_number_in_vies_is_no_flag(deps, sources):
    sources.results["vies"] = vies(False)

    assert (await build(deps)).flags == []


async def test_nothing_of_the_tax_status_reaches_claude(deps, sources, claude):
    told = {"vat_since": "1994-07-01", "vat_cash": True, "vat_split": True, "e_invoice": True}
    sources.results["anaf_company"] = company(**told, reactivated_on="2021-05-06")
    claude.answers = [[RISE, BAD], [RISE]]

    await build(deps)

    assert len(claude.requests) == 2
    for request in claude.requests:
        sent = str(request)
        for part in ("1994", "2021-05", "vat_", "e_invoice", "reactivated", "vies", "VIES"):
            assert part not in sent, part


async def test_the_contracts_are_in_the_report_but_never_reach_claude(deps, sources, claude, caplog):
    caplog.set_level("DEBUG")
    sources.results["contracts"] = won(newest=[award(buyer="PRIMARIA SECRETA", value=987_654)])
    sources.results["tenders"] = tenders(contracts=77, newest=[eu_award(55, buyer="PRIMARIA SECRETA")])
    claude.answers = [[RISE, BAD], [RISE]]

    built = await build(deps)

    assert built.result("contracts").awards.newest[0].value == 987_654
    assert Report.model_validate_json(built.model_dump_json()) == built
    assert ("contracts", CUI, TODAY) in sources.calls and ("tenders", CUI) in sources.calls
    # Neither a flag nor a sentence of the summary.
    assert built.flags == [] and "contract" not in " ".join(s.text for s in built.sentences)
    assert len(claude.requests) == 2
    for request in claude.requests:
        for part in ("SECRETA", "987", "contracts", "tender", "SEAP", "TED", "55-2026"):
            assert part not in str(request), part
    assert "SECRETA" not in caplog.text


async def test_the_eu_projects_are_in_the_report_but_never_reach_claude(deps, sources, claude, caplog):
    caplog.set_level("DEBUG")
    sources.results["eu_funds"] = eu_funds(project(title="TITLU SECRET", value=987_654, stage="terminated"))
    claude.answers = [[RISE, BAD], [RISE]]

    built = await build(deps)

    assert built.result("eu_funds").projects.newest[0].value == 987_654
    assert Report.model_validate_json(built.model_dump_json()) == built
    # By the name that ANAF has.
    assert ("eu_funds", CUI, "EXEMPLU SRL") in sources.calls
    assert built.flags == [] and "project" not in " ".join(s.text for s in built.sentences)
    assert len(claude.requests) == 2
    for request in claude.requests:
        for part in ("SECRET", "987", "eu_funds", "project", "POR", "terminated"):
            assert part not in str(request), part
    assert "SECRET" not in caplog.text


@pytest.mark.parametrize(
    ("result", "said"),
    [
        (failed("eu_funds"), "These sources could not be checked: EU-funded projects."),
        (eu_funds(missing=["POR"]), "These sources were checked only in part: EU-funded projects."),
        (eu_funds(project(), unclear=2), "These sources were checked only in part: EU-funded projects."),
    ],
    ids=["failed", "missing", "unclear"],
)
async def test_eu_projects_that_could_not_be_checked_are_named_in_the_summary(deps, sources, result, said):
    sources.results["eu_funds"] = result

    sentences = [sentence.text for sentence in (await build(deps)).sentences]

    assert said in sentences and "None of the automatic checks raised a flag." not in sentences


async def test_contracts_that_could_not_be_checked_are_named_in_the_summary(deps, sources):
    sources.results["contracts"] = failed("contracts")
    sources.results["tenders"] = tenders(partial=True, more=True)

    said = [sentence.text for sentence in (await build(deps)).sentences]

    assert "These sources could not be checked: public contracts in SEAP." in said
    assert "These sources were checked only in part: EU tenders in TED." in said
    assert "None of the automatic checks raised a flag." not in said


async def test_a_match_on_the_sanctions_list_is_a_flag_and_never_reaches_claude(deps, sources, claude, caplog):
    caplog.set_level("DEBUG")
    sources.results["sanctions"] = sanctions(1)
    claude.answers = [[RISE, BAD], [RISE]]

    built = await build(deps)

    assert [flag.code for flag in built.flags] == ["sanctions_name_match"]
    assert "It may be another company" in built.sentences[0].text
    assert Report.model_validate_json(built.model_dump_json()) == built
    # By the name that ANAF has.
    assert ("sanctions", "EXEMPLU SRL", deps.now()) in sources.calls
    assert len(claude.requests) == 2
    for request in claude.requests:
        for part in ("sanction", "EU.1", "matches"):
            assert part not in str(request), part
    assert "EU.1" not in caplog.text


async def test_a_sanctions_list_that_could_not_be_checked_is_named_in_the_summary(deps, sources):
    sources.results["sanctions"] = failed("sanctions")

    built = await build(deps)

    said = [sentence.text for sentence in built.sentences]
    assert "These sources could not be checked: EU sanctions list." in said
    assert built.flags == [] and "None of the automatic checks raised a flag." not in said


# --- The older years ---


async def test_the_older_years_reach_the_report(deps, sources):
    sources.older = Older(facts=financials({2015: HEALTHY_YEAR}).facts, since=2008, missing=[2009])

    result = await build(deps)

    assert sources.older_before == 2023
    assert result.result("anaf_financials").older == sources.older


async def test_older_years_are_kept_when_the_live_ones_fail(deps, sources):
    sources.results["anaf_financials"] = failed("anaf_financials")
    sources.older = Older(facts=financials({2015: HEALTHY_YEAR}).facts, since=2008)

    financial = (await build(deps)).result("anaf_financials")

    assert (financial.status, financial.partial, financial.older) == ("failed", False, sources.older)


async def test_older_years_do_not_change_the_status(deps, sources):
    sources.older = Older(facts=[], since=2008, missing=list(range(2008, 2023)))

    financial = (await build(deps)).result("anaf_financials")

    assert (financial.status, financial.partial) == ("ok", False)


async def test_a_report_from_before_the_history_is_not_reused(deps, sources):
    old = await build(deps)
    results = [result.model_copy(update={"older": None}) for result in old.results]
    await deps.pool.execute(
        "UPDATE report_cache SET report = $1", old.model_copy(update={"results": results}).model_dump_json()
    )
    sources.calls.clear()

    await build(deps)

    assert sources.calls


async def test_a_stored_report_without_the_field_still_parses(deps):
    stored = json.loads((await build(deps)).model_dump_json())
    for result in stored["results"]:
        del result["older"]

    parsed = Report.model_validate_json(json.dumps(stored))

    assert parsed.result("anaf_financials").older is None


# --- The report before the courts answer ---


@pytest.fixture
def soon(monkeypatch):
    monkeypatch.setattr(report, "_PRELIMINARY_AFTER_SECONDS", 0.05)


def held(sources, source="courts") -> asyncio.Event:
    """The source answers only once the returned event is set."""
    release = asyncio.Event()
    sources.behaviour[source] = release.wait
    return release


async def build_both(deps, on_preliminary, lang="en"):
    async def on_progress(event):
        pass

    check = report.build_report(CUI, lang, deps, on_progress, on_preliminary=on_preliminary)
    return await asyncio.wait_for(check, 10)


async def test_slow_courts_give_a_report_before_the_final_one(deps, sources, claude, soon):
    release = held(sources)
    early, stored = [], []

    async def on_preliminary(result):
        early.append(result)
        stored.append(await report.load_latest(deps.pool, CUI, "en"))
        release.set()

    final = await build_both(deps, on_preliminary)

    (preliminary,) = early
    assert preliminary.pending == ["courts"] and preliminary.result("courts") is None
    assert [r.source for r in preliminary.results] == [source for source in SOURCES if source != "courts"]
    assert texts(preliminary) == [RISE_SHOWN]
    assert stored == [None]
    assert final.pending == [] and final.result("courts").status == "ok"
    assert RISE_SHOWN in texts(final) and TEXTS["en"]["summary.no_flags"] in texts(final)
    assert await report.load_latest(deps.pool, CUI, "en") == final
    assert len(claude.requests) == 1


async def test_the_preliminary_report_has_the_flags_of_the_finished_sources(deps, sources, soon):
    release = held(sources)
    sources.results["anaf_company"] = company(inactive=True)
    early = []

    async def on_preliminary(result):
        early.append(result)
        release.set()

    await build_both(deps, on_preliminary)

    assert [flag.code for flag in early[0].flags] == ["inactive_anaf"]


@pytest.mark.parametrize("wait", [0, 0.1])
async def test_courts_that_answer_in_time_give_only_the_final_report(deps, sources, monkeypatch, wait):
    monkeypatch.setattr(report, "_PRELIMINARY_AFTER_SECONDS", 1)
    sources.behaviour["courts"] = lambda: asyncio.sleep(wait)
    early = []

    async def on_preliminary(result):
        early.append(result)

    final = await build_both(deps, on_preliminary)

    assert early == [] and final.pending == []


async def test_the_wait_starts_only_when_the_summary_is_written(deps, sources, claude, soon):
    release = held(sources)
    parse = claude.parse

    async def slow(**request):
        await asyncio.sleep(0.2)
        return await parse(**request)

    claude.parse = slow
    early = []

    async def on_preliminary(result):
        early.append(texts(result))
        release.set()

    await build_both(deps, on_preliminary)

    assert early == [[RISE_SHOWN]]


async def test_a_source_slower_than_the_summary_is_waited_for_too(deps, sources, soon):
    release = held(sources)
    sources.behaviour["tenders"] = lambda: asyncio.sleep(0.2)
    early = []

    async def on_preliminary(result):
        early.append(result)
        release.set()

    await build_both(deps, on_preliminary)

    assert early[0].result("tenders") is not None


async def test_courts_that_fail_late_give_a_final_report_that_says_so(deps, sources, soon):
    release = held(sources)
    sources.results["courts"] = failed("courts")
    early = []

    async def on_preliminary(result):
        early.append(result)
        release.set()

    final = await build_both(deps, on_preliminary)

    gap = TEXTS["en"]["summary.failed"].format(sources=TEXTS["en"]["source.courts"])
    assert gap in texts(final) and gap not in texts(early[0])


async def test_a_slow_preliminary_callback_does_not_delay_the_final_report(deps, sources, soon):
    release = held(sources)
    cancelled = []

    async def on_preliminary(result):
        release.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    final = await build_both(deps, on_preliminary)

    assert final.result("courts").status == "ok" and cancelled == [True]


async def test_a_failing_preliminary_callback_is_logged_by_its_kind(deps, sources, soon, caplog):
    release = held(sources)

    async def on_preliminary(result):
        release.set()
        raise RuntimeError("EXEMPLU SRL")

    final = await build_both(deps, on_preliminary)

    assert final.pending == []
    assert "the preliminary report could not be shown: RuntimeError" in caplog.text
    assert "EXEMPLU" not in caplog.text


@pytest.mark.parametrize("while_", ["waiting", "shown"])
async def test_a_cancelled_check_stops_the_preliminary_report_too(deps, sources, claude, monkeypatch, while_):
    monkeypatch.setattr(report, "_PRELIMINARY_AFTER_SECONDS", 0.2 if while_ == "waiting" else 0.05)
    held(sources)
    reached, events = asyncio.Event(), []

    async def on_preliminary(result):
        events.append("called")
        reached.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            events.append("cancelled")
            raise

    task = asyncio.create_task(build_both(deps, on_preliminary))
    if while_ == "waiting":
        async with asyncio.timeout(5):
            while not claude.requests:  # noqa: ASYNC110 - there is no event to wait for
                await asyncio.sleep(0.01)
    else:
        await asyncio.wait_for(reached.wait(), 5)
    before = asyncio.all_tasks()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.3)

    assert events == ([] if while_ == "waiting" else ["called", "cancelled"])
    assert all(other.done() for other in before - {asyncio.current_task()})


async def test_courts_that_answer_as_the_wait_ends_give_no_preliminary_report(monkeypatch):
    """`wait_for` can time out although the event was set meanwhile."""
    answered = asyncio.Event()

    async def timed_out(waited, timeout):  # noqa: ASYNC109 - the signature of `wait_for`
        waited.close()
        answered.set()
        raise TimeoutError

    monkeypatch.setattr(report.asyncio, "wait_for", timed_out)
    shown = []

    async def on_preliminary(result):
        shown.append(result)

    await report._show_preliminary(answered, lambda: "report", on_preliminary)

    assert shown == []


# --- The risk level ---


async def test_the_report_has_a_risk_level_and_stores_it(deps, pool):
    built = await build(deps)

    assert built.risk.level == "low"
    assert (await report.load_latest(deps.pool, CUI, "en")).risk == built.risk


async def test_the_preliminary_report_has_no_risk_level(deps, sources, soon):
    release = held(sources)
    early = []

    async def on_preliminary(result):
        early.append(result)
        release.set()

    final = await build_both(deps, on_preliminary)

    assert early[0].risk is None and final.risk is not None


async def test_a_report_from_before_the_risk_level_still_opens_but_is_made_again(deps, sources):
    stored = json.loads((await build(deps)).model_dump_json())
    del stored["risk"]
    await deps.pool.execute("UPDATE report_cache SET report = $1", json.dumps(stored))
    sources.calls.clear()

    assert (await report.load_latest(deps.pool, CUI, "en")).risk is None
    assert (await build(deps)).risk is not None
    assert sources.calls
