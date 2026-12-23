import asyncio
import json
import logging
from datetime import date
from itertools import pairwise
from pathlib import Path

import httpx
import pytest

from company_check.sources import anaf

FIXTURES = Path(__file__).parent / "fixtures"
CUI = 1590082
TVA_URL = "https://webservicesp.anaf.ro/api/PlatitorTvaRest/v9/tva"


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class FakeTime:
    def __init__(self) -> None:
        self.now = 100.0

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def fake_time(monkeypatch) -> FakeTime:
    """A fresh rate limiter per test that never really sleeps."""
    time = FakeTime()
    monkeypatch.setattr(anaf, "_limiter", anaf.RateLimiter(clock=time.clock, sleep=time.sleep))
    return time


def client_for(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def replies(*outcomes):
    """A handler that gives the outcomes in order, repeating the last one. Records the requests."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        outcome = outcomes[min(len(requests), len(outcomes) - 1)]
        requests.append(request)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, int):
            return httpx.Response(outcome)
        if isinstance(outcome, str):
            return httpx.Response(200, text=outcome)
        return httpx.Response(200, json=outcome)

    handler.requests = requests
    return handler


def balance(year: int, *rows: tuple[str, int]) -> dict:
    indicators = [
        {"indicator": f"I{n}", "val_indicator": v, "val_den_indicator": label} for n, (label, v) in enumerate(rows, 1)
    ]
    return {"an": year, "cui": CUI, "i": indicators}


async def company(outcome):
    async with client_for(replies(outcome)) as client:
        return await anaf.fetch_company(client, CUI)


async def financials(handler, years):
    async with client_for(handler) as client:
        return await anaf.fetch_financials(client, CUI, years)


def values(result) -> dict:
    return {fact.id.removeprefix(f"{result.source}."): fact.value for fact in result.facts}


async def test_company_facts():
    handler = replies(load("anaf_tva"))
    async with client_for(handler) as client:
        found, result = await anaf.fetch_company(client, CUI)

    assert (found.cui, found.name, found.reg_no, found.is_legal_entity) == (
        CUI,
        "OMV PETROM SA",
        "J1997008302407",
        True,
    )
    assert (result.source, result.status, result.partial) == ("anaf_company", "ok", False)
    assert values(result) == {
        "name": "OMV PETROM SA",
        "registration_number": "J1997008302407",
        "registration_status": "INREGISTRAT din data 23.10.1997",
        "registration_date": "1992-12-09",
        "legal_form": "SOCIETATE COMERCIALĂ PE ACŢIUNI",
        "vat_payer": True,
        "inactive": False,
        "address": "MUNICIPIUL BUCUREŞTI, SECTOR 1, STR. CORALILOR, NR.22, BL.PETROM CITY",
        "caen_code": "610",
    }
    sent = json.loads(handler.requests[0].content)
    assert (handler.requests[0].method, str(handler.requests[0].url)) == ("POST", TVA_URL)
    assert sent == [{"cui": CUI, "data": sent[0]["data"]}]
    for fact in result.facts:
        assert (fact.source, fact.source_url, fact.as_of) == (
            "anaf_company",
            TVA_URL,
            date.fromisoformat(sent[0]["data"]),
        )
        assert fact.id == f"anaf_company.{fact.key}"
        assert fact.retrieved_at.tzinfo is not None


async def test_inactive_and_deregistration_dates():
    body = load("anaf_tva")
    body["found"][0]["stare_inactiv"] |= {
        "statusInactivi": True,
        "dataInactivare": "2020-01-02",
        "dataRadiere": "2021-03-04",
    }
    _, result = await company(body)

    facts = values(result)
    assert (facts["inactive"], facts["inactive_since"], facts["deregistered_on"]) == (True, "2020-01-02", "2021-03-04")


@pytest.mark.parametrize(
    ("organization", "expected"),
    [(" persoana juridica ", True), ("PERSOANA FIZICA", False), ("PERSOANA JURIDICA STRAINA", False), ("", False)],
)
async def test_legal_entity(organization, expected):
    body = load("anaf_tva")
    body["found"][0]["date_generale"]["forma_organizare"] = organization
    found, _ = await company(body)

    assert found.is_legal_entity is expected


async def test_company_not_found():
    found, result = await company(load("anaf_tva_not_found"))

    assert (found, result.status, result.facts) == (None, "not_found", [])


@pytest.mark.parametrize(
    "body",
    [
        "<html>maintenance</html>",
        "[]",
        {},
        {"found": [], "notFound": []},
        {"found": [{"date_generale": {"cui": CUI}}], "notFound": []},
    ],
)
async def test_company_unexpected_body_fails(body):
    found, result = await company(body)

    assert (found, result.status, result.facts) == (None, "failed", [])


async def test_company_answer_for_another_cui_fails():
    body = load("anaf_tva")
    body["found"][0]["date_generale"]["cui"] = 14399840
    found, result = await company(body)

    assert (found, result.status) == (None, "failed")


@pytest.mark.parametrize("failure", [500, 503, 429, httpx.ReadTimeout("slow"), httpx.ConnectError("refused")], ids=repr)
async def test_transient_failure_is_retried_once(failure, caplog):
    handler = replies(failure)
    async with client_for(handler) as client:
        found, result = await anaf.fetch_company(client, CUI)

    assert (found, result.status, len(handler.requests)) == (None, "failed", 2)
    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    expected = type(failure).__name__ if isinstance(failure, Exception) else "HTTPStatusError"
    assert record.getMessage() == f"anaf_company fetch failed: {expected}"


async def test_retry_can_succeed():
    handler = replies(500, load("anaf_tva"))
    async with client_for(handler) as client:
        _, result = await anaf.fetch_company(client, CUI)

    assert result.status == "ok"


async def test_client_error_is_not_retried():
    handler = replies(404)
    async with client_for(handler) as client:
        _, result = await anaf.fetch_company(client, CUI)

    assert (result.status, len(handler.requests)) == ("failed", 1)


async def test_request_timeout_is_set():
    handler = replies(load("anaf_tva"))
    async with client_for(handler) as client:
        await anaf.fetch_company(client, CUI)

    assert handler.requests[0].extensions["timeout"]["read"] == 15


@pytest.mark.parametrize("fetch", ["company", "financials"])
async def test_cancellation_passes_through(fetch):
    with pytest.raises(asyncio.CancelledError):
        if fetch == "company":
            await company(asyncio.CancelledError())
        else:
            await financials(replies(asyncio.CancelledError()), [2024])


async def test_concurrent_requests_to_both_services_start_a_second_apart(fake_time):
    starts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        starts.append(fake_time.now)
        return httpx.Response(500)

    async with client_for(handler) as client:
        await asyncio.gather(anaf.fetch_company(client, CUI), anaf.fetch_financials(client, CUI, [2023, 2024]))

    assert len(starts) == 6
    assert all(later - earlier >= 1 for earlier, later in pairwise(starts))


async def test_a_sleep_that_ends_early_is_repeated(fake_time):
    async def short_sleep(seconds: float) -> None:
        await fake_time.sleep(seconds / 2 if seconds > 0.1 else seconds)

    limiter = anaf.RateLimiter(clock=fake_time.clock, sleep=short_sleep)
    await limiter.wait()
    first = fake_time.now
    await limiter.wait()

    assert fake_time.now - first >= 1


async def test_no_wait_when_the_last_request_was_long_ago(fake_time):
    handler = replies(load("anaf_tva"))
    async with client_for(handler) as client:
        await anaf.fetch_company(client, CUI)
        fake_time.now += 5
        before = fake_time.now
        await anaf.fetch_company(client, CUI)

    assert fake_time.now == before


async def test_financial_facts():
    handler = replies(load("anaf_bilant_2024"))
    result = await financials(handler, [2024])

    url = "https://webservicesp.anaf.ro/bilant?an=2024&cui=1590082"
    assert str(handler.requests[0].url) == url
    assert (result.source, result.status, result.partial) == ("anaf_financials", "ok", False)
    assert values(result) == {
        "net_revenue.2024": 29692697896,
        "net_profit.2024": 4143914310,
        "net_loss.2024": 0,
        "total_equity.2024": 37621075425,
        "total_debt.2024": 8682417713,
        "employees.2024": 7207,
    }
    for fact in result.facts:
        assert fact.id == f"anaf_financials.{fact.key}.2024"
        assert (fact.source_url, fact.as_of) == (url, date(2024, 12, 31))


async def test_net_loss_is_the_row_after_net_profit():
    body = balance(2024, ("Pierdere bruta", 900), ("Profit net", 0), ("Pierdere  brută", 800))
    result = await financials(replies(body), [2024])

    assert values(result) == {"net_profit.2024": 0, "net_loss.2024": 800}


async def test_labels_match_despite_spacing_diacritics_and_case():
    body = balance(
        2024,
        ("  Cifra de afaceri  netă ", 1),
        ("CAPITALURI-TOTAL , din care:", -2),
        ("datorii", 3),
        ("Număr mediu de salariaţi", 4),
        ("Pierdere netă", 5),
    )
    result = await financials(replies(body), [2024])

    assert values(result) == {
        "net_revenue.2024": 1,
        "total_equity.2024": -2,
        "total_debt.2024": 3,
        "employees.2024": 4,
        "net_loss.2024": 5,
    }


async def test_year_without_figures_is_skipped():
    handler = replies(load("anaf_bilant_2024"), load("anaf_bilant_no_figures"))
    result = await financials(handler, [2024, 2030])

    assert (result.status, result.partial, len(handler.requests)) == ("ok", False, 2)
    assert {fact.as_of.year for fact in result.facts} == {2024}


async def test_no_year_with_figures_is_not_found():
    result = await financials(replies(load("anaf_bilant_no_figures")), [2030])

    assert (result.status, result.partial, result.facts) == ("not_found", False, [])


async def test_one_failed_year_makes_the_result_partial():
    handler = replies(404, load("anaf_bilant_2024"))
    result = await financials(handler, [2023, 2024])

    assert (result.status, result.partial, len(result.facts)) == ("ok", True, 6)


async def test_all_years_failed():
    result = await financials(replies(500), [2023, 2024])

    assert (result.status, result.facts) == ("failed", [])


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        {},
        {"an": 2024, "cui": CUI},
        balance(2024, ("Stocuri", 1)),
        balance(2023, ("Profit net", 1)),
        balance(2024, ("Profit net", "n/a")),
    ],
)
async def test_financials_unexpected_body_fails(body):
    result = await financials(replies(body), [2024])

    assert (result.status, result.facts) == ("failed", [])
