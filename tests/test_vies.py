import asyncio

import httpx
import pytest

from company_check.sources import common, vies

CUI = 14399840
URL = f"https://ec.europa.eu/taxation_customs/vies/rest-api/ms/RO/vat/{CUI}"


def answer(**changed) -> dict:
    """An answer of VIES, with the parts that are not kept."""
    return {
        "isValid": True,
        "requestDate": "2026-12-24T10:00:00.000Z",
        "userError": "VALID",
        "name": "EXEMPLU SRL",
        "address": "STR. SECRETA 9",
        "vatNumber": str(CUI),
    } | changed


async def fetch(*outcomes):
    """The result when VIES answers in this way, the last one again and again, and the requests made."""
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        outcome = outcomes[min(len(requests), len(outcomes) - 1)]
        requests.append(request)
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, httpx.Response):
            return outcome
        return httpx.Response(200, json=outcome)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await vies.fetch_vat(client, CUI), requests


@pytest.mark.parametrize(("error", "valid"), [("VALID", True), ("INVALID", False)])
async def test_an_answer_is_one_fact(error, valid):
    result, requests = await fetch(answer(isValid=valid, userError=error))

    assert [(request.method, str(request.url)) for request in requests] == [("GET", URL)]
    assert (result.source, result.status, result.partial, result.url) == ("vies", "ok", False, URL)
    (fact,) = result.facts
    assert (fact.id, fact.key, fact.value, fact.source, fact.source_url) == ("vies.valid", "valid", valid, "vies", URL)
    assert fact.retrieved_at == result.retrieved_at and fact.retrieved_at.tzinfo
    assert fact.as_of == result.as_of
    # The name and the address are not needed, so they are not kept.
    assert "EXEMPLU" not in result.model_dump_json() and "SECRETA" not in result.model_dump_json()


@pytest.mark.parametrize(
    "outcome",
    [
        answer(isValid=False, userError="MS_MAX_CONCURRENT_REQ"),
        answer(isValid=False, userError="MS_UNAVAILABLE"),
        answer(isValid=False, userError="SECRET_WORDS"),
        # The two parts contradict each other.
        answer(isValid=True, userError="INVALID"),
        answer(isValid=False, userError="VALID"),
        # Another layout.
        {"valid": True},
        answer(isValid="true"),
        answer(userError=None),
        [],
        httpx.Response(200, text="<html>SECRET_WORDS</html>"),
        httpx.Response(404),
        httpx.Response(500),
        httpx.ConnectTimeout("SECRET_WORDS"),
    ],
)
async def test_without_a_clear_answer_it_failed_and_is_never_invalid(outcome, caplog):
    result, _ = await fetch(outcome)

    assert (result.source, result.status, result.facts) == ("vies", "failed", [])
    assert "vies fetch failed" in caplog.text and "SECRET_WORDS" not in caplog.text


async def test_a_server_error_is_tried_once_more():
    result, requests = await fetch(httpx.Response(500), answer())

    assert (result.status, len(requests)) == ("ok", 2)


async def test_a_server_that_sends_a_little_now_and_then_is_given_up(monkeypatch, caplog):
    monkeypatch.setattr(common, "LIVE_TIMEOUT_SECONDS", 0.2)

    async def trickle():
        while True:
            yield b" "
            await asyncio.sleep(0.01)

    result, requests = await asyncio.wait_for(fetch(httpx.Response(200, content=trickle())), 5)

    assert (result.source, result.status, result.facts, len(requests)) == ("vies", "failed", [], 1)
    assert "vies fetch failed: TimeoutError" in caplog.text


async def test_a_silent_server_is_not_asked_again():
    result, requests = await fetch(httpx.ReadTimeout("x"), answer())
    assert (result.status, len(requests)) == ("failed", 1)
