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


STANDARD_LABELS = [x["val_den_indicator"] for x in load("anaf_bilant_2024")["i"]]
# OMV Petrom's answer labels the net loss "Pierdere bruta"; other companies' say "Pierdere neta".
NET_LOSS_ROW = 18


def balance(year: int, labels: list[str] = STANDARD_LABELS, cui: int = CUI) -> dict:
    """A balance sheet where each row's value is its position, starting at 1."""
    rows = [{"indicator": f"I{n}", "val_indicator": n, "val_den_indicator": label} for n, label in enumerate(labels, 1)]
    return {"an": year, "cui": cui, "i": rows}


def relabelled(row: int, label: str) -> list[str]:
    return [*STANDARD_LABELS[:row], label, *STANDARD_LABELS[row + 1 :]]


POSITIONS = {
    "net_revenue.2024": 13,
    "net_profit.2024": 18,
    "net_loss.2024": 19,
    "total_equity.2024": 10,
    "total_debt.2024": 7,
    "employees.2024": 20,
    "fixed_assets.2024": 1,
    "current_assets.2024": 2,
    "inventories.2024": 3,
    "receivables.2024": 4,
    "cash.2024": 5,
    "total_income.2024": 14,
    "total_expenses.2024": 15,
}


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
        "vat_since": "1993-07-01",
        "vat_cash": False,
        "vat_split": False,
        "e_invoice": False,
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


async def test_reactivated_company_has_no_inactive_since():
    body = load("anaf_tva")
    body["found"][0]["stare_inactiv"] |= {
        "statusInactivi": False,
        "dataInactivare": "2020-01-02",
        "dataReactivare": "2020-05-06",
    }
    _, result = await company(body)

    facts = values(result)
    assert facts["inactive"] is False
    assert "inactive_since" not in facts


def with_blocks(**blocks) -> dict:
    """The answer with some of its parts changed, or left out if they are None."""
    body = load("anaf_tva")
    found = body["found"][0]
    for name, block in blocks.items():
        if block is None:
            del found[name]
        elif isinstance(block, dict):
            found[name] = found[name] | block
        else:
            found[name] = block
    return body


def period(start, end="") -> dict:
    return {"data_inceput_ScpTVA": start, "data_sfarsit_ScpTVA": end}


TAX_FACTS = ("vat_since", "vat_cash", "vat_split", "e_invoice", "reactivated_on")


async def tax_facts(body: dict) -> dict:
    """The facts about taxes, of a company whose check must succeed."""
    found, result = await company(body)
    assert found is not None and result.status == "ok"
    return {key: value for key, value in values(result).items() if key in TAX_FACTS}


async def test_the_tax_facts():
    body = with_blocks(
        inregistrare_scop_Tva={"perioade_TVA": [period("1993-07-01", "2010-01-01"), period("2012-03-04")]},
        inregistrare_RTVAI={"statusTvaIncasare": True},
        inregistrare_SplitTVA={"statusSplitTVA": True},
        date_generale={"statusRO_e_Factura": True},
        stare_inactiv={"dataInactivare": "2020-01-02", "dataReactivare": " 2020-05-06 "},
    )

    assert await tax_facts(body) == {
        "vat_since": "2012-03-04",
        "vat_cash": True,
        "vat_split": True,
        "e_invoice": True,
        "reactivated_on": "2020-05-06",
    }


@pytest.mark.parametrize("broken", [None, "x", 7, [], ["x"], {}])
@pytest.mark.parametrize("block", ["inregistrare_RTVAI", "inregistrare_SplitTVA"])
async def test_a_vat_block_that_is_missing_or_different_costs_only_its_fact(block, broken):
    body = with_blocks(**{block: broken})
    if broken == {}:
        body["found"][0][block] = {}

    assert await tax_facts(body) == {
        key: value
        for key, value in {"vat_since": "1993-07-01", "vat_cash": False, "vat_split": False, "e_invoice": False}.items()
        if key != {"inregistrare_RTVAI": "vat_cash", "inregistrare_SplitTVA": "vat_split"}[block]
    }


@pytest.mark.parametrize("broken", [None, "true", 1, "", []])
async def test_a_status_that_is_not_yes_or_no_is_no_fact(broken):
    body = with_blocks(
        inregistrare_RTVAI={"statusTvaIncasare": broken},
        inregistrare_SplitTVA={"statusSplitTVA": broken},
        date_generale={"statusRO_e_Factura": broken},
    )
    assert await tax_facts(body) == {"vat_since": "1993-07-01"}

    del body["found"][0]["date_generale"]["statusRO_e_Factura"]
    assert "e_invoice" not in await tax_facts(body)


@pytest.mark.parametrize(
    ("periods", "since"),
    [
        (None, None),
        ([], None),
        ("x", None),
        ({}, None),
        ([None, "x", {}], None),
        ([period("soon")], None),
        ([period(None)], None),
        # All of them are over.
        ([period("1993-07-01", "2010-01-01")], None),
        # Whether it is over cannot be told.
        ([period("1993-07-01", "soon")], None),
        ([period("1993-07-01", None)], "1993-07-01"),
        ([period("1993-07-01", " ")], "1993-07-01"),
        # Without the key, or with something else there, it cannot be told either.
        ([{"data_inceput_ScpTVA": "1993-07-01"}], None),
        ([period("1993-07-01", 0)], None),
        # In any order.
        ([period("2012-03-04"), period("1993-07-01", "2010-01-01"), None], "2012-03-04"),
        ([period("2012-03-04"), period("2015-03-04")], "2015-03-04"),
        ([period("2012-03-04"), period("2999-01-01")], "2012-03-04"),
    ],
)
async def test_the_start_of_the_current_vat_period(periods, since):
    body = with_blocks(inregistrare_scop_Tva={"perioade_TVA": periods})
    assert (await tax_facts(body)).get("vat_since") == since

    # A company that is no VAT payer is in no such period.
    body["found"][0]["inregistrare_scop_Tva"]["scpTVA"] = False
    assert "vat_since" not in await tax_facts(body)


async def test_vat_periods_that_are_missing():
    body = load("anaf_tva")
    del body["found"][0]["inregistrare_scop_Tva"]["perioade_TVA"]
    assert "vat_since" not in await tax_facts(body)


@pytest.mark.parametrize("broken", [None, "", 7, "soon", []])
async def test_a_reactivation_date_that_is_none(broken):
    body = with_blocks(stare_inactiv={"dataReactivare": broken})
    assert "reactivated_on" not in await tax_facts(body)

    del body["found"][0]["stare_inactiv"]["dataReactivare"]
    assert "reactivated_on" not in await tax_facts(body)


@pytest.mark.parametrize(
    ("organization", "expected"),
    [(" persoana juridica ", True), ("PERSOANA FIZICA", False), ("PERSOANA JURIDICA STRAINA", False), ("", False)],
)
async def test_legal_entity(organization, expected):
    body = load("anaf_tva")
    body["found"][0]["date_generale"]["forma_organizare"] = organization
    found, _ = await company(body)

    assert found.is_legal_entity is expected


def answer(status: int, **kwargs):
    return lambda request: httpx.Response(status, **kwargs)


async def test_company_not_found():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(404, json=load("anaf_tva_not_found"))

    async with client_for(handler) as client:
        found, result = await anaf.fetch_company(client, 99999992)

    assert (found, result.status, result.facts, len(requests)) == (None, "not_found", [], 1)


@pytest.mark.parametrize(
    "handler",
    [
        answer(404),
        answer(404, text="<html>Not Found</html>"),
        answer(404, json={"message": "no such page"}),
        answer(404, json={"found": [], "notFound": []}),
        answer(404, json={"found": [], "notFound": [14399840]}),
        answer(200, html="<html><head><title>Request Rejected</title></head></html>"),
    ],
)
async def test_company_other_error_answers_fail(handler):
    async with client_for(handler) as client:
        found, result = await anaf.fetch_company(client, CUI)

    assert (found, result.status, result.facts) == (None, "failed", [])


@pytest.mark.parametrize(
    "body",
    [
        "<html>maintenance</html>",
        "[]",
        {},
        {"found": [], "notFound": []},
        {"found": [], "notFound": [CUI]},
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
    assert record.getMessage().startswith(f"anaf_company fetch failed: {expected} at common.py:")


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
        "fixed_assets.2024": 36337358077,
        "current_assets.2024": 18898605129,
        "inventories.2024": 2582741714,
        "receivables.2024": 7168842949,
        "cash.2024": 8919405021,
        "total_income.2024": 33435310514,
        "total_expenses.2024": 28656904834,
    }
    for fact in result.facts:
        assert fact.id == f"anaf_financials.{fact.key}.2024"
        assert (fact.source_url, fact.as_of) == (url, date(2024, 12, 31))


@pytest.mark.parametrize("label", ["Pierdere neta", "Pierdere  neta", "Pierdere bruta"])
async def test_net_loss_is_the_row_after_net_profit(label):
    result = await financials(replies(balance(2024, relabelled(NET_LOSS_ROW, label))), [2024])

    assert values(result) == POSITIONS


async def test_labels_match_despite_spacing_diacritics_and_case():
    labels = [f"  {label.upper().replace(' ', '  ')} " for label in STANDARD_LABELS]
    labels[12] = "Cifra de afaceri netă"
    labels[9] = "CAPITALURI-TOTAL , din care:"
    labels[19] = "Număr mediu de salariaţi"
    result = await financials(replies(balance(2024, labels)), [2024])

    assert values(result) == POSITIONS


async def test_rows_are_read_in_the_order_of_their_codes():
    # As ANAF sends some sheets: the four asset rows, I1 to I4, come last.
    body = balance(2024)
    body["i"] = body["i"][4:] + body["i"][:4]
    result = await financials(replies(body), [2024])

    assert values(result) == POSITIONS


def recoded(row: int, code: str) -> dict:
    body = balance(2024)
    body["i"][row]["indicator"] = code
    return body


@pytest.mark.parametrize(
    "body",
    [
        recoded(1, "I1"),
        recoded(19, "I21"),
        recoded(0, "I0"),
        recoded(0, "1"),
        recoded(0, "I01"),
        recoded(0, ""),
        {**balance(2024), "i": balance(2024)["i"][:-1]},
        {**balance(2024), "i": [*balance(2024)["i"], {"indicator": "I21", "val_indicator": 5}]},
    ],
    ids=["duplicate", "out of range", "zero", "no letter", "leading zero", "empty", "missing", "extra"],
)
async def test_a_sheet_without_exactly_the_codes_of_the_form_is_unsupported(body):
    result = await financials(replies(body), [2024])

    assert (result.status, result.facts) == ("failed", [])


async def test_codes_in_order_do_not_make_up_for_swapped_labels():
    labels = [*STANDARD_LABELS[:11], STANDARD_LABELS[12], STANDARD_LABELS[11], *STANDARD_LABELS[13:]]
    body = balance(2024, labels)
    body["i"] = body["i"][4:] + body["i"][:4]
    result = await financials(replies(body), [2024])

    assert (result.status, result.facts) == ("failed", [])


@pytest.mark.parametrize(
    "labels",
    [
        *([*STANDARD_LABELS[:row], *STANDARD_LABELS[row + 1 :]] for row in range(len(STANDARD_LABELS))),
        [*STANDARD_LABELS[:11], STANDARD_LABELS[12], STANDARD_LABELS[11], *STANDARD_LABELS[13:]],
        [*STANDARD_LABELS, "Profit net"],
    ],
    ids=[*(f"without row {row + 1}" for row in range(20)), "swapped rows", "repeated row"],
)
async def test_incomplete_or_reordered_form_yields_nothing(labels):
    result = await financials(replies(balance(2024, labels)), [2024])

    assert (result.status, result.facts) == ("failed", [])


@pytest.mark.parametrize(("name", "cui"), [("anaf_bilant_insurer", 14360018), ("anaf_bilant_bank", 5022670)])
async def test_other_forms_are_unsupported(name, cui, caplog):
    async with client_for(replies(load(name))) as client:
        result = await anaf.fetch_financials(client, cui, [2024])

    assert (result.status, result.facts) == ("failed", [])
    (record,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert record.getMessage().startswith("anaf_financials fetch failed: UnsupportedFormError at anaf.py:")


async def test_unsupported_form_in_one_year_makes_the_result_partial():
    handler = replies(balance(2023, ["Cifra de afaceri neta"]), load("anaf_bilant_2024"))
    result = await financials(handler, [2023, 2024])

    assert (result.status, result.partial) == ("ok", True)
    assert {fact.as_of.year for fact in result.facts} == {2024}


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

    assert (result.status, result.partial, len(result.facts)) == ("ok", True, 13)


async def test_all_years_failed():
    result = await financials(replies(500), [2023, 2024])

    assert (result.status, result.facts) == ("failed", [])


async def test_a_failed_year_without_any_figure_is_failed_not_empty():
    handler = replies(500, 500, load("anaf_bilant_no_figures"))
    result = await financials(handler, [2023, 2030])

    assert (result.status, result.partial, result.facts) == ("failed", False, [])


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        {},
        {"an": 2024, "cui": CUI},
        balance(2023),
        balance(2024, cui=14399840),
        {**balance(2024), "i": [{"val_den_indicator": "Profit net", "val_indicator": "n/a"}]},
    ],
)
async def test_financials_unexpected_body_fails(body):
    result = await financials(replies(body), [2024])

    assert (result.status, result.facts) == ("failed", [])


@pytest.mark.parametrize("outcome", [load("anaf_bilant_no_figures"), balance(2030, [])])
async def test_a_result_without_figures_still_says_where_and_when_it_looked(outcome):
    result = await financials(replies(outcome), [2030])

    assert result.url == "https://webservicesp.anaf.ro/bilant?an=2030&cui=1590082"
    assert result.retrieved_at is not None


async def test_the_company_result_says_where_and_when_it_looked():
    _, result = await company(load("anaf_tva"))
    async with client_for(lambda request: httpx.Response(404, json=load("anaf_tva_not_found"))) as client:
        _, unknown = await anaf.fetch_company(client, 99999992)

    for checked in (result, unknown):
        assert checked.url == TVA_URL
        assert checked.retrieved_at is not None and checked.as_of is not None
