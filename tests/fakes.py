"""A bot that talks to no one, and stand-ins for the sources and Claude."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import GetMe, GetUpdates, SendDocument, SendMessage, SendRichMessage, TelegramMethod
from aiogram.types import Chat, Message, User
from facts import (
    HEALTHY_YEAR,
    TODAY,
    company,
    contracts,
    courts,
    eu_funds,
    financials,
    registry,
    sanctions,
    tenders,
    vies,
)

from company_check import graph
from company_check.config import Settings
from company_check.models import Company, Older

TOKEN = "42:" + "a" * 35

CUI = 14399840
RISE = "Net revenue rose from {anaf_financials.net_revenue.2024} to {anaf_financials.net_revenue.2025}."
NOW = datetime(2026, 12, 23, 10, tzinfo=UTC)


class FakeSession(BaseSession):
    """Records every request. `fail(method)` may return an exception to raise for it."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[TelegramMethod] = []
        self.fail = lambda method: None

    async def close(self) -> None:
        pass

    async def stream_content(self, *args, **kwargs) -> AsyncGenerator[bytes, None]:
        raise NotImplementedError
        yield

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109 - aiogram's signature
        self.requests.append(method)
        if error := self.fail(method):
            raise error
        if isinstance(method, (SendMessage, SendRichMessage, SendDocument)):
            chat = Chat(id=method.chat_id, type="private")
            return Message(message_id=len(self.requests), date=datetime.now(UTC), chat=chat).as_(bot)
        if isinstance(method, GetMe):
            return User(id=42, is_bot=True, first_name="Test", username="test_bot")
        if isinstance(method, GetUpdates):
            return []
        return True

    def of(self, kind: type) -> list:
        return [request for request in self.requests if isinstance(request, kind)]


def fake_bot() -> Bot:
    return Bot(TOKEN, session=FakeSession())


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
        return (self.company.model_copy(update={"cui": cui}) if result.status == "ok" else None), result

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
        return self.older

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


def settings(**values):
    return Settings(_env_file=None, telegram_bot_token="test", postgres_password="test", **values)


@pytest.fixture
def deps(pool, sources, claude, clock):
    return graph.Deps(
        http=None,
        pool=pool,
        claude=claude,
        settings=settings(),
        today=lambda: clock.today,
        now=lambda: clock.now,
    )
