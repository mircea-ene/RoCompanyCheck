import asyncio
import logging
import re
from datetime import date, timedelta
from itertools import pairwise
from pathlib import Path
from xml.sax.saxutils import escape

import httpx
import pytest
from defusedxml import ElementTree

from company_check.models import CategoryCount, CourtParty, SourceResult
from company_check.names import normalize_name
from company_check.sources import courts
from company_check.sources.courts import fetch_cases

FIXTURE = (Path(__file__).parent / "fixtures" / "courts_cases.xml").read_text(encoding="utf-8")
TODAY = date(2026, 12, 23)
NO_CASES = {
    "case_count": 0,
    "own_insolvency_count": 0,
    "unclear_match_count": 0,
    "unclear_insolvency_count": 0,
    "searched_from": "2023-12-23",
}
TOO_SLOW = httpx.ReadTimeout("slow")


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(courts, "_today", lambda: TODAY)
    # Each test has an event loop of its own.
    monkeypatch.setattr(courts, "_slots", asyncio.Semaphore(3))


def envelope(body: str) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?><soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        f"<soap:Body>{body}</soap:Body></soap:Envelope>"
    )


def answer(*cases: str) -> str:
    return envelope(
        f'<CautareDosareResponse xmlns="portalquery.just.ro"><CautareDosareResult>{"".join(cases)}'
        "</CautareDosareResult></CautareDosareResponse>"
    )


def case(
    number="1/3/2026",
    court="TribunalulCLUJ",
    day="2026-01-01",
    category="Civil",
    subject="pretentii",
    parties=(("ALFA SRL", "Reclamant"),),
) -> str:
    people = "".join(
        f"<DosarParte><nume>{escape(name)}</nume><calitateParte>{role}</calitateParte></DosarParte>"
        for name, role in parties
    )
    return (
        f"<Dosar><parti>{people}</parti><numar>{number}</numar><data>{day}T00:00:00</data>"
        f"<institutie>{court}</institutie><obiect>{escape(subject)}</obiect>"
        f"<categorieCazNume>{category}</categorieCazNume><stadiuProcesualNume>Fond</stadiuProcesualNume></Dosar>"
    )


async def fetch(*outcomes, name="ALFA SRL"):
    """Fetch with replies given in order, repeating the last one. Returns the result and the requests."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        outcome = outcomes[min(len(requests), len(outcomes) - 1)]
        requests.append(request)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, int):
            return httpx.Response(outcome)
        return httpx.Response(200, text=outcome)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await fetch_cases(client, name), requests


def values(result) -> dict:
    return {fact.id.removeprefix("courts."): fact.value for fact in result.facts}


@pytest.mark.parametrize(
    "name",
    [
        "S.C. Alfa S.R.L.",
        "SC ALFA SRL",
        "S. C. ALFA S. R. L.",
        "  alfa,  s.r.l ",
        "Alfa Societate cu Răspundere Limitată",
    ],
)
def test_spellings_of_one_company_are_equal(name):
    assert normalize_name(name) == normalize_name("ALFA SRL")


def test_sa_spellings_are_equal():
    assert normalize_name("Alfa S.A.") == normalize_name("ALFA SOCIETATE PE ACŢIUNI") == "ALFA SA"


def test_diacritics_are_ignored_in_both_forms():
    assert normalize_name("Şantierul Ţiriac") == normalize_name("Șantierul Țiriac") == "SANTIERUL TIRIAC"


@pytest.mark.parametrize("other", ["ALFA CONSTRUCT SRL", "ALFA SA", "ALFA", "ALFA SRL IN FALIMENT", "ALFA SRL-D"])
def test_other_names_differ(other):
    assert normalize_name(other) != normalize_name("ALFA SRL")


@pytest.mark.parametrize(
    "party",
    [
        "ALFA SRL - în faliment",
        "SC ALFA SRL ÎN INSOLVENŢĂ",
        "ALFA SRL (în reorganizare judiciară)",
        "ALFA SRL - societate în insolvenţă",
        "ALFA SRL in lichidare",
        "ALFA SRL - în procedură de insolvenţă",
        "ALFA SRL - în dizolvare",
        "ALFA SRL (radiată)",
        "ALFA SRL, în concordat preventiv",
        "ALFA SRL prin administrator judiciar BETA SPRL",
        "ALFA SRL, prin lichidator BETA SPRL",
    ],
)
async def test_status_suffix_is_matched(party):
    result, _ = await fetch(answer(case(parties=[(party, "Debitor")])))
    assert values(result)["case_count"] == 1


@pytest.mark.parametrize(
    "party",
    [
        "ALFA CONSTRUCT SRL",
        "ALFA SA",
        "BETA SPRL lichidator al ALFA SRL",
        "ALFA CONSTRUCT SRL prin administrator",
        "ALFA SA BUCURESTI",
        "ALFA SRL-D",
    ],
)
async def test_similar_names_are_not_matched(party):
    result, _ = await fetch(answer(case(parties=[(party, "Debitor")])))
    assert result.status == "ok"
    assert values(result) == NO_CASES


async def test_facts_from_the_fixture():
    result, _ = await fetch(FIXTURE)
    assert (result.source, result.status, result.partial) == ("courts", "ok", False)
    got = values(result)
    # The 2019 case is older than three years, and ALFA CONSTRUCT SRL is another company.
    assert (got["case_count"], got["own_insolvency_count"]) == (3, 1)
    # Own insolvency first, then newest.
    assert [got[f"case_number.{n}"] for n in (1, 2, 3)] == ["100/3/2025", "300/211/2026", "200/3/2026"]
    assert got["case_court.1"] == "TribunalulBUCURESTI"
    assert got["case_date.1"] == "2025-03-10"
    assert got["case_category.1"] == "Faliment"
    assert got["searched_from"] == "2023-12-23"
    assert got["case_stage.2"] == "Apel"
    assert got["case_role.3"] == "Creditor"
    assert got["case_insolvency.1"] == "own"
    assert got["case_insolvency.3"] == "other"
    assert "case_insolvency.2" not in got
    fact = next(f for f in result.facts if f.id == "courts.case_number.1")
    assert (fact.key, fact.source, fact.source_url, fact.as_of) == (
        "case_number",
        "courts",
        "http://portal.just.ro",
        TODAY,
    )


async def test_no_other_party_name_appears_anywhere(caplog):
    caplog.set_level(logging.DEBUG)
    result, _ = await fetch(FIXTURE)
    text = normalize_name(" ".join(str(fact.value) for fact in result.facts) + caplog.text)
    parties = [normalize_name(node.text) for node in ElementTree.fromstring(FIXTURE).iter("{portalquery.just.ro}nume")]
    words = {word for party in parties for word in party.split()} - {"ALFA", "SC", "SRL", "SA", "IN"}
    words -= {"PRIN", "ADMINISTRATOR", "JUDICIAR", "INSOLVENTA"}
    assert {"IONESCU", "DELTA", "BETA"} <= words
    assert not words & set(re.findall(r"\w+", text))
    # Free text can name people who are not parties, so no subject is published.
    assert not any(fact.key == "case_subject" for fact in result.facts)
    assert "PRETENTII" not in text


@pytest.mark.parametrize(
    ("category", "subject"),
    [
        ("Faliment", "cerere"),
        ("Civil", "procedura insolvenței"),
        ("Civil", "INSOLVENTA"),
        ("Litigii cu profesioniştii", "faliment - angajare răspundere"),
    ],
)
@pytest.mark.parametrize(
    ("role", "expected"),
    [("Debitor", "own"), ("Intimat Debitor", "own"), ("Creditor", "other"), ("Intimat Creditor", "other")],
)
async def test_insolvency_is_own_only_for_the_debtor(category, subject, role, expected):
    result, _ = await fetch(answer(case(category=category, subject=subject, parties=[("ALFA SRL", role)])))
    assert values(result)["case_insolvency.1"] == expected
    assert values(result)["own_insolvency_count"] == (expected == "own")


async def test_debtor_in_another_kind_of_case_is_not_insolvent():
    result, _ = await fetch(answer(case(subject="somaţie de plată", parties=[("ALFA SRL", "Debitor")])))
    assert "case_insolvency.1" not in values(result)
    assert values(result)["own_insolvency_count"] == 0


async def test_duplicates_at_one_court_are_merged():
    result, _ = await fetch(
        answer(
            case(category="Faliment", parties=[("ALFA SRL", "Creditor")]),
            case(category="Faliment", parties=[("ALFA SRL", "Debitor")]),
            case(court="CurteadeApelCLUJ"),
        )
    )
    got = values(result)
    assert (got["case_count"], got["own_insolvency_count"]) == (2, 1)
    assert got["case_role.1"] == "Creditor, Debitor"


async def test_three_year_boundary():
    result, _ = await fetch(answer(case("1/1", day="2023-12-23"), case("2/1", day="2023-12-22")))
    assert values(result)["case_count"] == 1
    assert values(result)["case_number.1"] == "1/1"


async def test_at_most_twenty_cases_are_listed_but_all_are_counted():
    old = case("old/1", day="2024-01-01", category="Faliment", parties=[("ALFA SRL", "Debitor")])
    newer = [case(f"{n}/1", day=f"2026-02-{n:02}") for n in range(1, 26)]
    result, _ = await fetch(answer(*newer, old))
    got = values(result)
    assert got["case_count"] == 26
    assert got["case_number.1"] == "old/1"
    assert got["case_number.2"] == "25/1"
    assert got["case_number.20"] == "7/1"
    assert "case_number.21" not in got


async def test_every_matched_case_has_a_key_that_names_no_party():
    owned = [
        case(number=f"{n}/2", category="Faliment", day="2010-01-01", parties=[("ALFA SRL", "Debitor")]) for n in (1, 2)
    ]
    others = [
        case(number=f"{n}/1", parties=[("ALFA SRL", "Parat"), ("SECRET NAME SRL", "Reclamant")]) for n in range(30)
    ]
    unmatched = case(number="9/9", parties=[("SECRET NAME SRL", "Debitor")])

    result, _ = await fetch(answer(*others, *owned, unmatched))

    assert len(result.case_keys) == 32
    assert result.case_keys[0] == ("1/2", "TribunalulCLUJ", True, date(2010, 1, 1))
    assert {key.number for key in result.case_keys} == {f"{n}/1" for n in range(30)} | {"1/2", "2/2"}
    assert "SECRET" not in result.model_dump_json(exclude={"overview"})
    assert SourceResult.model_validate_json(result.model_dump_json()) == result
    assert values(result)["case_count"] == 32


def test_a_result_stored_before_the_keys_still_loads():
    stored = '{"source": "courts", "status": "ok", "facts": [], "partial": true}'

    assert SourceResult.model_validate_json(stored).case_keys is None


async def test_request():
    _, [request] = await fetch(answer(), name="S.C. Alfa & Fiii S.R.L.")
    assert (request.method, str(request.url)) == ("POST", "http://portalquery.just.ro/query.asmx")
    assert request.headers["SOAPAction"] == '"portalquery.just.ro/CautareDosare"'
    assert request.headers["Content-Type"] == "text/xml; charset=utf-8"
    assert request.extensions["timeout"]["read"] == 40
    root = ElementTree.fromstring(request.content)
    search = root.find(".//{portalquery.just.ro}CautareDosare")
    # No dates: they are only used when this search is too slow.
    assert [child.tag.split("}")[1] for child in search] == ["numeParte", "institutie"]
    assert search[0].text == "Alfa & Fiii"


@pytest.mark.parametrize(
    ("name", "term"),
    [
        ("OLTCHIM SA", "OLTCHIM"),
        ("SC ALFA-BETA SRL-D", "ALFA-BETA"),
        ("ŞANTIERUL NAVAL S.A.", "ŞANTIERUL NAVAL"),
        ("ALFA SOCIETATE CU RĂSPUNDERE LIMITATĂ", "ALFA"),
    ],
)
async def test_search_term_is_the_name_without_legal_form(name, term):
    _, [request] = await fetch(answer(), name=name)
    assert ElementTree.fromstring(request.content).findtext(".//{portalquery.just.ro}numeParte") == term


async def test_name_with_nothing_to_search_for_fails_without_a_request():
    result, requests = await fetch(answer(), name="S.C. S.R.L.")
    assert (result.status, requests) == ("failed", [])


async def test_empty_answer_is_ok():
    # What the service sends when nothing matches: no result element at all.
    result, _ = await fetch(envelope('<CautareDosareResponse xmlns="portalquery.just.ro" />'))
    assert result.status == "ok"
    assert values(result) == NO_CASES


@pytest.mark.parametrize(
    "body",
    [
        envelope("<soap:Fault><faultcode>soap:Server</faultcode></soap:Fault>"),
        "<!DOCTYPE html><html><body><br></body></html>",
        "<html></html>",
        "<soap:Envelope",
        "",
        envelope(""),
        '<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>',
        answer("<Dosar><numar>1</numar></Dosar>"),
    ],
)
async def test_unusable_answer_fails(body, caplog):
    result, _ = await fetch(body)
    assert (result.status, result.facts) == ("failed", [])
    assert "courts fetch failed" in caplog.text


@pytest.mark.parametrize("failure", [httpx.ConnectError("down"), 429, 500])
async def test_transient_failure_is_retried_once(failure):
    result, requests = await fetch(failure)
    assert (result.status, len(requests)) == ("failed", 2)


async def test_retry_can_succeed():
    result, requests = await fetch(500, answer())
    assert (result.status, result.partial, len(requests)) == ("ok", False, 2)


async def test_cancellation_passes_through():
    with pytest.raises(asyncio.CancelledError):
        await fetch(asyncio.CancelledError())


@pytest.mark.parametrize("day", ["2023-12-22", "2009-01-15"])
async def test_own_insolvency_is_kept_at_any_age(day):
    own = case("1/1", day=day, category="Faliment", parties=[("ALFA SRL", "Debitor")])
    other = case("2/1", day=day, category="Faliment", parties=[("ALFA SRL", "Creditor")])
    plain = case("3/1", day=day, parties=[("ALFA SRL", "Debitor")])
    result, _ = await fetch(answer(own, other, plain))
    got = values(result)
    assert (got["case_count"], got["own_insolvency_count"], got["case_number.1"]) == (1, 1, "1/1")


async def test_bare_name_matches_are_only_counted_as_unclear():
    bare = [("ALFA", "Debitor")]
    result, _ = await fetch(
        answer(
            case("1/1", category="Faliment", parties=bare),
            case("1/1", category="Faliment", parties=bare),
            case("2/1", parties=bare),
            case("3/1", parties=[("ALFA", "Pârât"), ("ALFA SRL", "Reclamant")]),
            case("4/1", day="2009-01-01", category="Faliment", parties=bare),
            case("5/1", parties=[("ALFA SA", "Pârât")]),
            case("6/1", parties=[("ALFA CONSTRUCT", "Pârât")]),
        )
    )
    got = values(result)
    assert (got["case_count"], got["own_insolvency_count"], got["unclear_match_count"]) == (1, 0, 2)
    assert got["case_number.1"] == "3/1"


async def test_name_without_legal_form_has_no_unclear_matches():
    result, _ = await fetch(answer(case(parties=[("ALFA", "Pârât")])), name="ALFA")
    assert (values(result)["case_count"], values(result)["unclear_match_count"]) == (1, 0)


def window_of(request: httpx.Request) -> tuple[str, str] | None:
    """The dates a request asks for, or None for the undated search."""
    search = ElementTree.fromstring(request.content).find(".//{portalquery.just.ro}CautareDosare")
    if search.find("{portalquery.just.ro}dataStart") is None:
        return None
    assert [child.tag.split("}")[1] for child in search] == ["numeParte", "institutie", "dataStart", "dataStop"]
    return tuple(search.findtext(f"{{portalquery.just.ro}}{tag}") for tag in ("dataStart", "dataStop"))


async def fetch_large(window_reply, undated=TOO_SLOW):
    """Fetch for a company whose undated search gets `undated`; `window_reply(start)` answers each window."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        window = window_of(request)
        outcome = undated if window is None else window_reply(window[0][:10])
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, int):
            return httpx.Response(outcome)
        return httpx.Response(200, text=outcome)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await fetch_cases(client, "ALFA SRL"), requests


@pytest.mark.parametrize("undated", [httpx.ReadTimeout("slow"), 524])
async def test_slow_undated_search_falls_back_to_the_months_of_three_years(undated):
    result, requests = await fetch_large(lambda start: answer(), undated)
    assert (result.status, result.partial) == ("ok", True)
    assert values(result)["searched_from"] == "2023-12-23"
    first, *windows = [window_of(r) for r in requests]
    assert first is None
    # The newest first, in case the time runs out.
    assert windows[0][0] == "2026-11-23T00:00:00"
    windows.sort()
    # What is dated after today comes last.
    assert windows.pop() == ("2026-12-23T00:00:00", "2100-01-01T23:59:59")
    assert len(windows) == 36
    assert windows[0][0] == "2023-12-23T00:00:00"
    assert windows[-1][1] == "2026-12-23T23:59:59"
    # Neighbouring windows share the boundary day, so that nothing falls between them.
    assert all(stop[:10] == start[:10] for (_, stop), (start, _) in pairwise(windows))
    assert {stop[10:] for _, stop in windows} == {"T23:59:59"}
    assert {r.extensions["timeout"]["read"] for r in requests[1:]} == {15}
    assert requests[0].extensions["timeout"]["read"] == 40


async def test_a_case_seen_in_two_windows_is_counted_once():
    both = answer(case("1/1", day="2026-06-23"), case("2/1", day="2026-06-23", parties=[("ALFA", "Pârât")]))
    result, _ = await fetch_large(lambda start: both)
    assert (values(result)["case_count"], values(result)["unclear_match_count"]) == (1, 1)


async def test_failed_windows_leave_the_others(monkeypatch):
    async def at_once(work, *args):
        return work(*args)

    # An answer that a thread reads late would end a row of failures late.
    monkeypatch.setattr(courts.asyncio, "to_thread", at_once)

    def reply(start: str):
        return answer(case(start, day=start)) if start >= "2026-06" else httpx.ReadTimeout("slow")

    result, requests = await fetch_large(reply)
    assert (result.status, result.partial) == ("ok", True)
    assert values(result)["case_count"] == 6
    # Nothing is known from before the oldest answer.
    assert values(result)["searched_from"] == "2026-06-23"
    # A window that timed out is not asked again, and the search stops when too many failed in a row.
    # Two more may have been on their way.
    assert 1 + 6 + 5 <= len(requests) <= 1 + 6 + 5 + 2


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), 524, "<html></html>"])
async def test_all_windows_failed(failure):
    result, _ = await fetch_large(lambda start: failure)
    assert (result.status, result.facts) == ("failed", [])


async def test_window_is_retried_once_after_another_error():
    _, requests = await fetch_large(lambda start: 500 if start == "2026-11-23" else answer())
    assert len(requests) == 39


@pytest.mark.parametrize("companies", [1, 3])
async def test_at_most_three_requests_run_at_once_in_the_whole_process(companies):
    running = most = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal running, most
        running += 1
        most = max(most, running)
        for _ in range(5):
            await asyncio.sleep(0)
        running -= 1
        if window_of(request) is None:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, text=answer())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results = await asyncio.gather(*(fetch_cases(client, "ALFA SRL") for _ in range(companies)))
    assert most == 3
    assert [result.status for result in results] == ["ok"] * companies


@pytest.mark.parametrize("cancel", ["the fetch", "one window"])
async def test_cancellation_leaves_no_window_running(cancel):
    started = asyncio.Event()
    release = asyncio.Event()
    running = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal running
        window = window_of(request)
        if window is None:
            raise httpx.ReadTimeout("slow")
        running += 1
        try:
            if running == 3:
                started.set()
            if cancel == "one window" and window[0].startswith("2025-12"):
                await started.wait()
                release.set()
                raise asyncio.CancelledError
            await (release.wait() if cancel == "one window" else asyncio.Event().wait())
            return httpx.Response(200, text=answer())
        finally:
            running -= 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = asyncio.create_task(fetch_cases(client, "ALFA SRL"))
        async with asyncio.timeout(5):
            await started.wait()
            if cancel == "the fetch":
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert running == 0


@pytest.mark.parametrize("party", ["ALFA", "ALFA SRL CLUJ", "S.C. ALFA S.R.L. Cluj-Napoca", "ALFA SRL CONSTRUCT"])
async def test_possible_own_insolvency_is_only_counted_as_unclear(party):
    result, _ = await fetch(answer(case(category="Faliment", parties=[(party, "Intimat Debitor")])))
    assert values(result) == NO_CASES | {"unclear_match_count": 1, "unclear_insolvency_count": 1}


@pytest.mark.parametrize(
    ("party", "company"),
    [("ALFA SA BUCURESTI", "ALFA SRL"), ("ALFA SA", "ALFA SRL"), ("ALFA SRL-D", "ALFA SRL"), ("ALFA NORD", "ALFA")],
)
async def test_another_legal_form_or_name_is_not_even_unclear(party, company):
    result, _ = await fetch(answer(case(category="Faliment", parties=[(party, "Debitor")])), name=company)
    assert values(result) == NO_CASES


@pytest.mark.parametrize(
    ("category", "role"),
    [("Faliment", "Creditor"), ("Civil", "Debitor")],
)
async def test_unclear_insolvency_needs_an_insolvency_case_and_the_debtor_role(category, role):
    parties = [("ALFA SRL CLUJ", role), ("BETA SRL", "Debitor")]
    result, _ = await fetch(answer(case(category=category, parties=parties)))
    assert values(result) == NO_CASES | {"unclear_match_count": 1}


async def test_unclear_insolvency_is_counted_at_any_age_and_once_per_case():
    old = case("1/1", day="2009-01-01", category="Faliment", parties=[("ALFA SRL CLUJ", "Debitor")])
    result, _ = await fetch(answer(old, old))
    assert values(result) == NO_CASES | {"unclear_insolvency_count": 1}


async def test_a_matched_case_is_never_unclear():
    parties = [("ALFA SRL", "Creditor"), ("ALFA SRL CLUJ", "Debitor")]
    result, _ = await fetch(
        answer(
            case("1/1", category="Faliment", parties=parties),
            case("2/1", day="2009-01-01", category="Faliment", parties=parties),
        )
    )
    got = values(result)
    assert (got["case_count"], got["own_insolvency_count"], got["case_insolvency.1"]) == (1, 0, "other")
    assert (got["unclear_match_count"], got["unclear_insolvency_count"]) == (0, 0)


def term_of(request: httpx.Request) -> str:
    return ElementTree.fromstring(request.content).findtext(".//{portalquery.just.ro}numeParte")


@pytest.mark.parametrize(
    "name",
    [
        "ALFA SRL - ÎN INSOLVENŢĂ",
        "ALFA SRL ÎN INSOLVENȚĂ",
        "ALFA SRL (în reorganizare judiciară)",
        "ALFA SRL - societate în insolvenţă",
        "ALFA SRL IN FALIMENT",
        "ALFA SRL - în procedură de insolvenţă",
        "ALFA SRL, in lichidare",
        'S.C. "ALFA" S.R.L.',
        "SC „ALFA” SRL",
        '"ALFA SRL"',
        "S.C. ''ALFA'' S.R.L. - in insolventa",
    ],
)
async def test_status_and_quotes_in_the_company_name_are_left_out(name):
    result, [request] = await fetch(answer(case()), name=name)
    assert term_of(request) == "ALFA"
    assert values(result)["case_count"] == 1


@pytest.mark.parametrize(
    "state",
    [
        "- ÎN DIZOLVARE",
        "ÎN DIZOLVARE",
        "(RADIATĂ)",
        "- SUSPENDATĂ",
        "SUCEAVA (RADIATA)",
        "ÎN LICHIDARE VOLUNTARĂ",
        "- ÎN CONCORDAT PREVENTIV",
        "ÎN PROCEDURA INSOLVENȚEI",
        "- ÎN INSOLVENȚĂ, IN INSOLVENCY, EN PROCEDURE COLLECTIVE",
    ],
)
@pytest.mark.parametrize(
    "party", ["ALFA SRL", "S.C. ALFA S.R.L. - în insolvență", "ALFA SRL - ÎN DIZOLVARE", "ALFA SRL (radiată)"]
)
async def test_any_state_in_the_company_name_is_left_out(state, party):
    result, [request] = await fetch(answer(case(parties=[(party, "Debitor")])), name=f"ALFA SRL {state}")
    assert term_of(request) == "ALFA"
    assert values(result)["case_count"] == 1


async def test_a_state_without_a_legal_form_before_it_is_left_out():
    result, [request] = await fetch(answer(case(parties=[("ALFA-COOP", "Debitor")])), name="ALFA-COOP (RADIATĂ)")
    assert term_of(request) == "ALFA-COOP"
    assert values(result)["case_count"] == 1


@pytest.mark.parametrize("form", ["SNC", "SCS", "SCA", "RA"])
@pytest.mark.parametrize("separator", [".", ". "])
async def test_dotted_legal_forms_are_the_same_company(form, separator):
    dotted = separator.join(form) + "."
    assert normalize_name(f"S.C. ALFA {dotted}") == f"ALFA {form}"
    result, [request] = await fetch(answer(case(parties=[(f"ALFA {form}", "Reclamant")])), name=f"ALFA {dotted}")
    assert term_of(request) == "ALFA"
    assert values(result)["case_count"] == 1


def test_sc_before_initials_is_not_read_as_a_legal_form():
    assert normalize_name("S.C. A.B. SRL") == normalize_name("A.B. SRL")


BAD_ENCODING = '<?xml version="1.0" encoding="no-such-encoding"?><a/>'


async def test_unknown_encoding_fails():
    result, _ = await fetch(BAD_ENCODING)
    assert result.status == "failed"


async def test_unknown_encoding_in_every_window_fails():
    result, _ = await fetch_large(lambda start: BAD_ENCODING)
    assert result.status == "failed"


async def test_unknown_encoding_in_one_window_leaves_the_others():
    result, _ = await fetch_large(lambda start: BAD_ENCODING if start < "2026" else answer(case(start, day=start)))
    assert (result.status, values(result)["case_count"]) == ("ok", 11)


@pytest.mark.parametrize(
    "body",
    [
        answer("<Other />"),
        answer(case(), "<Other />"),
        answer("some<Error>text</Error>"),
        answer(case().replace("parti>", "other>")),
        answer(case(parties=[])),
    ],
)
async def test_unexpected_structure_fails(body):
    result, _ = await fetch(body)
    assert (result.status, result.facts) == ("failed", [])


@pytest.mark.parametrize(
    "broken",
    [
        case(number=""),
        case(court=""),
        case(parties=[]),
    ],
)
async def test_a_bad_record_fails_only_its_window(broken):
    result, _ = await fetch_large(lambda start: answer(broken) if start < "2026" else answer(case(start, day=start)))
    assert (result.status, result.partial) == ("ok", True)
    assert values(result)["case_count"] == 11


@pytest.mark.parametrize(
    "role",
    [
        "Debitor",
        "Debitoare",
        "DEBITOR",
        "Intimat debitoare",
        "Intimat DEBITOR",
        "Apelant Debitor",
        "Recurent Debitor",
        "Contestator Debitor",
        "Debitor Debitor",
        "Debitor prin administrator special",
    ],
)
async def test_debtor_roles(role):
    result, _ = await fetch(answer(case(category="Faliment", parties=[("ALFA SRL", role)])))
    assert values(result)["case_insolvency.1"] == "own"
    unclear, _ = await fetch(answer(case(category="Faliment", parties=[("ALFA SRL CLUJ", role)])))
    assert values(unclear)["unclear_insolvency_count"] == 1


@pytest.mark.parametrize(
    "role",
    [
        "Codebitor",
        "Creditor al debitorului",
        "Administrator judiciar al debitorului",
        "Lichidator debitoare",
        "Debitor COMITETUL CREDITORILOR",
        "Intimat",
    ],
)
async def test_other_roles_are_not_the_debtor(role):
    result, _ = await fetch(answer(case(category="Faliment", parties=[("ALFA SRL", role)])))
    assert values(result)["case_insolvency.1"] == "other"
    unclear, _ = await fetch(answer(case(category="Faliment", parties=[("ALFA SRL CLUJ", role)])))
    assert values(unclear)["unclear_insolvency_count"] == 0


async def test_insolvency_and_debtor_role_from_different_records_are_not_own():
    result, _ = await fetch(
        answer(
            case(category="Faliment", parties=[("ALFA SRL", "Creditor")]),
            case(parties=[("ALFA SRL", "Debitor")]),
        )
    )
    assert (values(result)["own_insolvency_count"], values(result)["case_insolvency.1"]) == (0, "other")


@pytest.mark.parametrize("newest_first", [False, True])
async def test_the_newest_record_gives_the_date_and_stage(newest_first):
    old = case(day="2009-01-01")
    new = case(day="2026-05-05").replace(">Fond<", ">Apel<")
    result, _ = await fetch(answer(*((new, old) if newest_first else (old, new))))
    got = values(result)
    assert (got["case_count"], got["case_date.1"], got["case_stage.1"]) == (1, "2026-05-05", "Apel")


@pytest.mark.parametrize("party", ["ALFA - în faliment", "ALFA IN INSOLVENTA", "ALFA prin lichidator BETA SPRL"])
async def test_name_without_form_but_with_status_is_unclear(party):
    result, _ = await fetch(answer(case(category="Faliment", parties=[(party, "Debitor")])))
    assert values(result) == NO_CASES | {"unclear_match_count": 1, "unclear_insolvency_count": 1}


async def test_the_result_says_where_and_when_it_looked():
    result, _ = await fetch(answer())

    assert (result.url, result.as_of) == (courts.PORTAL_URL, TODAY)
    assert result.retrieved_at is not None


# --- Characters that XML does not allow ---


@pytest.mark.parametrize(
    "illegal",
    ["\x00", "\x0b", "\x1f", "&#0;", "&#x0;", "&#x0000;", "&#11;", "&#x1F;", "&#0008;"]
    + ["&#xD800;", "&#xdfff;", "&#55296;", "&#xFFFE;", "&#65535;", "&#x110000;", f"&#{'9' * 5000};"],
)
async def test_a_character_that_xml_forbids_does_not_cost_the_answer(illegal):
    result, _ = await fetch(answer(case(subject="pretentii").replace("pretentii", f"pre{illegal}tentii")))
    assert (result.status, values(result)["case_count"]) == ("ok", 1)


def test_the_characters_that_xml_allows_stay():
    text = "a&#13;&#x103;&#xFFFD;&#x10FFFF;&#0065;\t\r\nș&amp;&#xE000;".encode()
    assert courts._readable(text) == text


async def test_an_entity_is_still_refused():
    bomb = answer(case()).replace("<soap:Envelope", '<!DOCTYPE x [<!ENTITY a "b">]><soap:Envelope', 1)
    result, _ = await fetch(bomb)
    assert result.status == "failed"


# --- Answers that stop at the most cases the service gives ---


async def fetch_from(cases, monkeypatch, cap=3, ordered=True, left_out=(), fails=None, hangs=None):
    """Fetch from a service that has these cases, given as number, day and other options, and gives `cap` at most.

    The undated answer lacks the cases in `left_out`.
    """
    monkeypatch.setattr(courts, "_CAP", cap)
    windows = []

    async def handler(request: httpx.Request) -> httpx.Response:
        found = sorted(cases, key=lambda each: each[1])
        if window := window_of(request):
            first, last = (moment[:10] for moment in window)
            windows.append((first, last))
            if fails and fails(first, last):
                raise httpx.ReadTimeout("slow")
            if hangs and hangs(first, last):
                await asyncio.sleep(30)
            found = [each for each in [*found, *left_out] if first <= each[1] <= last]
        found = found[:cap] if ordered else found[:cap][::-1]
        return httpx.Response(200, text=answer(*(case(number, day=day, **more) for number, day, more in found)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await fetch_cases(client, "ALFA SRL")
    return result, windows


INSOLVENT = {"category": "Faliment", "parties": [("ALFA SRL", "Debitor")]}
OLD = [("1/98", "1998-09-21", INSOLVENT), ("2/99", "1999-01-01", {}), ("3/23", "2023-08-07", {})]
AFTER = [("4/23", "2023-08-07", INSOLVENT), ("5/23", "2023-10-01", INSOLVENT), ("6/24", "2024-02-02", {})]
RECENT = [("7/26", "2026-01-01", {}), ("8/26", "2026-12-23", {})]


def numbers(result) -> list[str]:
    return sorted(key.number for key in result.case_keys)


@pytest.mark.parametrize("ordered", [True, False])
async def test_after_a_capped_answer_the_whole_history_is_searched(monkeypatch, ordered):
    # Older than the last case of the capped answer, and yet not in it.
    left_out = ("9/99", "1999-02-02", INSOLVENT)
    result, windows = await fetch_from(OLD + AFTER + RECENT, monkeypatch, ordered=ordered, left_out=[left_out])

    assert (result.status, result.partial) == ("ok", False)
    # The own insolvency cases of any age, and the others of three years.
    assert numbers(result) == ["1/98", "4/23", "5/23", "6/24", "7/26", "8/26", "9/99"]
    assert values(result)["searched_from"] == "2023-12-23"
    # The last three years by month and first, then the years before, each from its newest window on.
    assert windows[0] == ("2026-11-23", "2026-12-23")
    assert windows.index(("2023-12-23", "2024-01-23")) < windows.index(("2022-12-23", "2023-12-23"))
    # Without a gap: each window starts by the day after another one stops.
    covered = "1799-12-31"
    for first, last in sorted(windows):
        assert date.fromisoformat(first) <= date.fromisoformat(covered) + timedelta(days=1)
        covered = max(covered, last)
    assert (min(windows)[0], covered) == ("1800-01-01", "2100-01-01")


async def test_a_capped_answer_keeps_what_no_window_can_find(monkeypatch):
    unusual = [("1/80", "1980-01-01", INSOLVENT), ("2/0", "", INSOLVENT), ("3/0", "", {})]
    result, _ = await fetch_from(unusual + RECENT, monkeypatch)
    assert result.partial is False
    assert numbers(result) == ["1/80", "2/0", "3/0", "7/26", "8/26"]


async def test_when_the_time_is_up_the_oldest_years_are_missing(monkeypatch):
    monkeypatch.setattr(courts, "_TOTAL_SECONDS", 0.5)
    recent = [(f"{n}/26", f"2026-11-{n}", {}) for n in range(24, 29)]
    result, windows = await fetch_from(OLD + AFTER + recent, monkeypatch, hangs=lambda first, last: first < "2015")
    assert (result.status, result.partial) == ("ok", True)
    assert {"4/23", "5/23", "6/24"} | {number for number, *_ in recent} <= set(numbers(result))
    assert values(result)["searched_from"] == "2023-12-23"
    # The recent months are searched to the end, halves included, before any year is.
    assert max(n for n, (first, _) in enumerate(windows) if first >= "2023-12-23") < min(
        n for n, (first, _) in enumerate(windows) if first < "2023-12-23"
    )


async def test_a_year_that_fails_makes_the_result_partial(monkeypatch):
    result, _ = await fetch_from(OLD + AFTER + RECENT, monkeypatch, fails=lambda first, last: first < "1995")
    assert (result.status, result.partial, len(result.case_keys)) == ("ok", True, 6)


async def test_an_answer_below_the_cap_needs_no_more_searches(monkeypatch):
    result, windows = await fetch_from(RECENT, monkeypatch)
    assert (result.partial, windows, len(result.case_keys)) == (False, [], 2)


async def test_a_window_that_reaches_the_cap_is_split(monkeypatch):
    month = [(f"{day}/26", f"2026-11-{day}", {}) for day in range(24, 31)]
    result, windows = await fetch_from(OLD + month, monkeypatch)
    assert result.partial is False
    assert set(numbers(result)) == {"1/98"} | {number for number, *_ in month}
    assert len(windows) == len(set(windows))


async def test_a_day_that_reaches_the_cap_makes_the_result_partial(monkeypatch):
    day = [(f"{n}/26", "2026-11-25", {}) for n in range(3)]
    result, windows = await fetch_from(OLD + day, monkeypatch)
    assert (result.status, result.partial) == ("ok", True)
    assert ("2026-11-25", "2026-11-25") in windows


async def test_a_failed_window_after_a_capped_answer_makes_the_result_partial(monkeypatch):
    result, _ = await fetch_from(OLD + AFTER + RECENT, monkeypatch, fails=lambda first, last: first == "2025-12-23")
    assert (result.status, result.partial) == ("ok", True)
    assert numbers(result) == ["1/98", "4/23", "5/23", "6/24", "8/26"]


async def test_when_the_time_is_up_what_was_found_is_returned_as_partial(monkeypatch):
    monkeypatch.setattr(courts, "_TOTAL_SECONDS", 0.3)
    monkeypatch.setattr(courts, "_CAP", 1)

    async def handler(request: httpx.Request) -> httpx.Response:
        window = window_of(request)
        if window and window[0] < "2026-11":
            await asyncio.sleep(30)
        day = window[0][:10] if window else "2001-01-01"
        return httpx.Response(200, text=answer(case(day, day=day)) if not window else answer())

    async with asyncio.timeout(5), httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await fetch_cases(client, "ALFA SRL")
    assert (result.status, result.partial) == ("ok", True)
    assert values(result)["searched_from"] == "2026-11-23"


async def test_an_undated_search_that_trickles_in_is_given_up(monkeypatch):
    monkeypatch.setattr(courts, "_UNDATED_SECONDS", 0.05)

    async def handler(request: httpx.Request) -> httpx.Response:
        if window_of(request) is None:
            await asyncio.sleep(30)
        return httpx.Response(200, text=answer(case()))

    async with asyncio.timeout(5), httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await fetch_cases(client, "ALFA SRL")
    assert (result.status, result.partial, numbers(result)) == ("ok", True, ["1/3/2026"])


# --- Cases without a date ---


@pytest.mark.parametrize("day", ["", "soon", "0001-01-01"])
async def test_a_case_without_a_date_is_kept_last_and_without_one(day):
    undated = [case("9/1", day=day), case("8/1", day=day, **INSOLVENT)]
    result, _ = await fetch(answer(*undated, case("7/1")))
    assert [(key.number, key.filed) for key in result.case_keys] == [
        ("8/1", None),
        ("7/1", date(2026, 1, 1)),
        ("9/1", None),
    ]
    got = values(result)
    assert (got["case_date.2"], "case_date.1" in got, "case_date.3" in got) == ("2026-01-01", False, False)


async def test_a_record_with_a_date_gives_it_to_the_case():
    result, _ = await fetch(answer(case(day=""), case(day="2026-05-05"), case(day="")))
    assert [key.filed for key in result.case_keys] == [date(2026, 5, 5)]


async def test_a_case_of_the_capped_answer_is_kept_when_the_windows_fail(monkeypatch):
    result, _ = await fetch_from(
        [(f"{n}/26", f"2026-0{n}-01", {}) for n in range(1, 8)], monkeypatch, fails=lambda first, _: first < "2026-06"
    )
    assert (result.partial, values(result)["searched_from"]) == (True, "2023-12-23")
    assert numbers(result) == ["1/26", "2/26", "3/26", "7/26"]


# --- What the service does wrong, and how far the search goes ---


async def test_cases_with_a_mistyped_date_are_found_by_the_windows(monkeypatch):
    mistyped = [("1/20", "1820-01-01", INSOLVENT), ("2/62", "2062-01-01", {})]
    result, _ = await fetch_from(OLD + AFTER, monkeypatch, left_out=mistyped)
    assert (result.partial, {"1/20", "2/62"} <= set(numbers(result))) == (False, True)


@pytest.mark.parametrize("undated", ["slow", "capped"])
async def test_without_an_answer_about_the_last_years_the_search_failed(monkeypatch, undated):
    monkeypatch.setattr(courts, "_CAP", 1)

    def reply(start: str):
        # The window for what is dated after today is no answer about the last three years.
        return answer() if start >= "2026-12-23" else httpx.ReadTimeout("slow")

    reply_undated = TOO_SLOW if undated == "slow" else answer(case(day="1999-01-01", category="Faliment"))
    result, _ = await fetch_large(reply, reply_undated)
    assert (result.status, result.facts, result.overview) == ("failed", [], None)


async def test_the_search_stops_after_failures_in_a_row_and_asks_for_no_earlier_years(monkeypatch):
    result, windows = await fetch_from(
        OLD + AFTER + RECENT, monkeypatch, fails=lambda first, last: "2020" < first < "2026-06"
    )
    assert (result.status, result.partial) == ("ok", True)
    assert not [first for first, _ in windows if first < "2023"]
    assert len(windows) < 20


async def test_a_few_failures_do_not_stop_the_search():
    asked = []

    def reply(start: str):
        asked.append(start)
        return httpx.ReadTimeout("slow") if len(asked) % 2 else answer()

    result, requests = await fetch_large(reply)
    assert (result.status, len(requests)) == ("ok", 38)


async def test_the_total_time_also_limits_the_wait_for_a_turn(monkeypatch):
    monkeypatch.setattr(courts, "_TOTAL_SECONDS", 0.05)
    monkeypatch.setattr(courts, "_slots", asyncio.Semaphore(0))
    async with asyncio.timeout(5):
        result, requests = await fetch(answer())
    assert (result.status, requests) == ("failed", [])


@pytest.mark.parametrize("separator", ["\x0b", "\x0c", "\x1c", "\x1f", "&#x1F;", "&#11;"])
async def test_a_separator_does_not_join_two_words(separator):
    party = case(parties=[("ALFA_SRL", "Debitor")], category="Faliment").replace("ALFA_SRL", f"ALFA{separator}SRL")
    result, _ = await fetch(answer(party))
    assert values(result)["own_insolvency_count"] == 1


@pytest.mark.parametrize("character", ["\ufffe", "\uffff"])
async def test_a_raw_noncharacter_is_left_out(character):
    result, _ = await fetch(answer(case(parties=[(f"AL{character}FA SRL", "Debitor")])))
    assert (result.status, values(result)["case_count"]) == ("ok", 1)


# --- The overview: who started the cases ---


GROUPS = ("started", "against", "own_insolvency", "creditor", "criminal", "other")


def groups(result) -> dict[str, int]:
    """The groups that have cases. All of them together are the cases of the fact."""
    found = {group: getattr(result.overview, group) for group in GROUPS}
    assert sum(found.values()) == result.overview.total == values(result)["case_count"]
    assert sum(category.cases for category in result.overview.categories) == result.overview.total
    return {group: count for group, count in found.items() if count}


def at(stage: str, role: str, **options) -> str:
    """A record in which ALFA SRL has this role at this stage."""
    others = options.pop("others", ())
    return case(parties=[("ALFA SRL", role), *others], **options).replace(">Fond<", f">{stage}<")


@pytest.mark.parametrize(
    ("stage", "role", "group"),
    [
        ("Fond", "Reclamant", "started"),
        ("Fond", "Petent", "started"),
        ("Fond", "Contestator", "started"),
        ("Fond", "Creditor", "started"),
        ("Fond", "Creditor Reclamant", "started"),
        ("Fond", "Pârât", "against"),
        ("Fond", "PARAT", "against"),
        ("Fond", "Intimat", "against"),
        ("Fond", "Debitor", "against"),
        ("Fond", "Intervenient", "other"),
        ("Fond", "Terţ poprit", "other"),
        ("Fond", "Parte responsabilă civilmente", "other"),
        ("Fond", "Pârât Reclamant", "other"),
        ("Fond", "Intimat Creditor", "other"),
        ("Fond", "", "other"),
        ("Fond", "Reclamant prin mandatar pârât", "started"),
        ("Fond", "Administrator judiciar reclamant", "other"),
        ("Apel", "Apelant Reclamant", "started"),
        ("Recurs", "Intimat Reclamant", "started"),
        ("Apel", "Apelant Contestator", "started"),
        ("Apel", "Intimat Pârât", "against"),
        ("Recurs", "Recurent Pârât", "against"),
        ("Apel", "Apelant", "other"),
        ("Apel", "Intimat", "other"),
        ("Recurs", "Recurent", "other"),
        ("Apel", "Intimat Creditor", "other"),
        ("Contestaţie în anulare - Apel", "Contestator", "other"),
        ("Revizuire - Fond", "Intimat", "other"),
    ],
)
async def test_who_started_a_case(stage, role, group):
    result, _ = await fetch(answer(at(stage, role)))
    assert groups(result) == {group: 1}


@pytest.mark.parametrize(
    ("role", "group"),
    [
        ("Creditor", "creditor"),
        ("Intimat Creditor", "creditor"),
        ("Contestator Creditor", "creditor"),
        ("Debitor", "own_insolvency"),
        ("Pârât", "against"),
        ("Reclamant", "started"),
        ("Intimat", "other"),
    ],
)
async def test_the_groups_of_an_insolvency(role, group):
    result, _ = await fetch(answer(at("Fond", role, category="Faliment")))
    assert groups(result) == {group: 1}


@pytest.mark.parametrize("role", ["Parte civilă", "Inculpat", "Intimat", "Reclamant"])
async def test_a_criminal_case_is_no_suit(role):
    result, _ = await fetch(answer(at("Fond", role, category="Penal", others=[("BETA SRL", "Reclamant")])))
    assert groups(result) == {"criminal": 1}
    assert result.overview.suing == []


async def test_an_appeal_takes_the_side_from_the_first_instance_whatever_its_age_and_court():
    first = at("Fond", "Pârât", day="2015-01-01", others=[("BETA SRL", "Reclamant")])
    appeal = at("Apel", "Apelant", court="CurteadeApelCLUJ", others=[("BETA SRL", "Intimat")])
    result, _ = await fetch(answer(appeal, first))
    assert groups(result) == {"against": 1}
    assert result.overview.suing == [CourtParty("BETA SRL", 1, date(2026, 1, 1))]


async def test_the_first_instance_outweighs_a_later_role():
    result, _ = await fetch(answer(at("Apel", "Intimat Reclamant"), at("Fond", "Pârât")))
    assert groups(result) == {"against": 1}


async def test_contradicting_roles_at_first_instance_are_unclear():
    result, _ = await fetch(answer(at("Fond", "Reclamant"), at("Fond", "Pârât")))
    assert groups(result) == {"other": 1}


async def test_the_overview_counts_every_case_and_category_and_no_unclear_match():
    mixed = [case(f"{n}/1", day=f"2026-02-{n:02}", category="Civil" if n % 2 else "Penal") for n in range(1, 26)]
    unclear = case("9/9", parties=[("ALFA", "Reclamant")])
    old = case("8/8", day="2010-01-01")
    result, _ = await fetch(answer(*mixed, unclear, old))
    assert groups(result) == {"started": 13, "criminal": 12}
    assert result.overview.categories == [CategoryCount("Civil", 13), CategoryCount("Penal", 12)]


# --- The overview: who sues the company ---


async def test_suing_parties_are_named_once_with_their_cases_and_latest_date():
    result, _ = await fetch(
        answer(
            at("Fond", "Pârât", number="1/1", day="2025-01-01", others=[("SC BETA SRL", "Reclamant")]),
            at("Fond", "Pârât", number="2/1", day="2026-02-02", others=[("S.C. „Beta” S.R.L.", "Reclamant")]),
            at("Fond", "Pârât", number="3/1", day="2024-03-03", others=[("SC BETA SRL prin avocat X Y", "Reclamant")]),
            at("Fond", "Intimat", number="4/1", others=[("MINISTERUL ALFA", "Contestator")]),
        )
    )
    assert result.overview.suing == [
        CourtParty("SC BETA SRL", 3, date(2026, 2, 2)),
        CourtParty("MINISTERUL ALFA", 1, date(2026, 1, 1)),
    ]
    assert result.overview.suing_more == 0


async def test_people_who_sue_are_listed_as_the_court_writes_them_and_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    people = [("Exemplu Vasile", "Reclamant"), ("EXEMPLU VASILE prin avocat ALTUL", "Reclamant")]
    people += [("EXEMPLU-ŞTEFAN  ELENA", "Reclamant"), ("EXEMPLU VASILE", "Reclamant")]
    people += [("MARTOR VASILE", "Martor"), ("PARTE VASILE", "Pârât")]
    result, _ = await fetch(answer(at("Fond", "Pârât", others=people)))
    day = date(2026, 1, 1)
    assert result.overview.suing == [
        CourtParty("EXEMPLU VASILE", 1, day),
        CourtParty("EXEMPLU-ŞTEFAN ELENA", 1, day),
    ]
    assert not [word for word in ("EXEMPLU", "Exemplu", "ALTUL") if word in caplog.text]
    assert not [word for word in ("ALTUL", "MARTOR", "PARTE") if word in result.model_dump_json()]


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        ("BETA\u202e\u200b SRL", "BETA SRL"),
        ("BETA\t\nSRL", "BETA SRL"),
        ("„BETA” SRL - în insolvenţă", "BETA SRL"),
        ("X" * 300, "X" * 119 + "…"),
        ("PRINTEX SRL", "PRINTEX SRL"),
        ("BETA SRL legal reprezentată de EXEMPLU VASILE", "BETA SRL"),
        ("EXEMPLU VASILE, reprezentat prin avocat ALTUL", "EXEMPLU VASILE"),
        ("EXEMPLU VASILE - cu domiciliul ales la ALTUL", "EXEMPLU VASILE"),
        ("BETA SRL CU SEDIUL ÎN CLUJ", "BETA SRL"),
        ("EXEMPLU VASILE, domiciliat în CLUJ", "EXEMPLU VASILE"),
        ("EXEMPLU ELENA DOMICILIATĂ IN CLUJ", "EXEMPLU ELENA"),
        ("EXEMPLU VASILE CU DOM. ALES LA ALTUL", "EXEMPLU VASILE"),
        ("BETA SRL reprezentata\u0306 de ALTUL", "BETA SRL"),
        # Here "prin" is a part of the name.
        ("PRIN FORTA SRL", "PRIN FORTA SRL"),
        ("SC PRIN FORTA SRL", "SC PRIN FORTA SRL"),
        ("ASOCIATIA PRIN NOI INSINE", "ASOCIATIA PRIN NOI INSINE"),
        ("ASOCIATIA PRIN NOI INSINE prin avocat ALTUL", "ASOCIATIA PRIN NOI INSINE"),
        ("ASOCIATIA prin avocat ALTUL", "ASOCIATIA"),
        ("SINDICATUL ALFA SRL", "SINDICATUL ALFA SRL"),
    ],
)
async def test_how_a_suing_party_is_written(written, shown):
    result, _ = await fetch(answer(at("Fond", "Pârât", others=[(written, "Reclamant")])))
    assert [party.name for party in result.overview.suing] == [shown]


@pytest.mark.parametrize(
    "written",
    ["", "...", "prin avocat ALTUL", "PRIN MANDATAR EXEMPLU VASILE", "cu sediul ales la ALTUL", "prin av. ALTUL"],
)
async def test_a_party_without_a_name_is_left_out_and_its_case_counted(written):
    result, _ = await fetch(answer(at("Fond", "Pârât", others=[(written, "Reclamant")])))
    assert result.overview.suing == []
    assert result.overview.suing_unnamed == 1


async def test_the_records_name_only_parties_that_sue():
    others = [("EXEMPLU VASILE", "Martor"), ("BETA SRL", "Reclamant"), ("GAMA SRL", "Intervenient")]
    against = courts._records(answer(at("Fond", "Pârât", others=others)).encode(), "ALFA SRL")
    started = courts._records(answer(at("Fond", "Reclamant", others=others)).encode(), "ALFA SRL")
    assert "BETA" in repr(against)
    assert not [name for name in ("EXEMPLU", "GAMA") if name in repr(against)]
    assert "BETA" not in repr(started)


@pytest.mark.parametrize("company_role", ["Reclamant", "Contestator", "Intervenient", "Pârât Reclamant"])
async def test_nobody_sues_in_a_case_that_is_not_against_the_company(company_role):
    result, _ = await fetch(answer(at("Fond", company_role, others=[("BETA SRL", "Reclamant")])))
    assert result.overview.suing == []


async def test_creditors_in_the_insolvency_of_another_do_not_sue_the_company():
    others = [("BETA SRL", "Creditor"), ("GAMA SRL", "Debitor")]
    result, _ = await fetch(answer(at("Fond", "Creditor", category="Faliment", others=others)))
    assert groups(result) == {"creditor": 1}
    assert result.overview.suing == []


async def test_who_claims_in_the_own_insolvency_of_any_age():
    others = [
        ("BETA SRL", "Creditor"),
        ("DIRECŢIA GAMA", "Creditor Preşedinte al Comitetului Creditorilor"),
        ("DELTA SPRL", "Administrator judiciar"),
        ("OMEGA SRL", "Intervenient"),
        ("EXEMPLU VASILE", "Creditor"),
    ]
    result, _ = await fetch(answer(at("Fond", "Debitor", category="Faliment", day="2010-01-01", others=others)))
    assert [party.name for party in result.overview.suing] == []
    assert [party.name for party in result.overview.creditors] == ["BETA SRL", "DIRECŢIA GAMA", "EXEMPLU VASILE"]


@pytest.mark.parametrize("role", ["Debitor", "Contestator", "Creditor", "Reclamant"])
async def test_the_debtor_role_decides_in_the_own_insolvency(role):
    """A company in insolvency often contests something in it too, or is listed as its own creditor."""
    others = [("ALFA SRL", role), ("BETA SRL", "Creditor"), ("GAMA SRL", "Reclamant"), ("DELTA SRL", "Creditor Pârât")]
    result, _ = await fetch(answer(at("Fond", "Debitor", category="Faliment", others=others)))
    assert groups(result) == {"own_insolvency": 1}
    assert [party.name for party in result.overview.creditors] == ["BETA SRL", "DELTA SRL"]
    assert [party.name for party in result.overview.suing] == ["GAMA SRL"]
    assert (result.overview.suing_unnamed, result.overview.creditors_unnamed) == (0, 0)


async def test_a_party_can_be_a_creditor_and_sue():
    others = [("BETA SRL", "Contestator Creditor"), ("GAMA SRL", "Creditor")]
    result, _ = await fetch(
        answer(
            at("Fond", "Debitor", number="1/1", category="Faliment", others=others),
            at("Fond", "Pârât", number="2/1", others=[("GAMA SRL", "Reclamant")]),
        )
    )
    both = [CourtParty(name, 1, date(2026, 1, 1)) for name in ("BETA SRL", "GAMA SRL")]
    assert result.overview.suing == result.overview.creditors == both


def in_insolvency(role: str, creditor: str, **options) -> str:
    return at(options.pop("stage", "Fond"), role, category="Faliment", others=[(creditor, "Creditor")], **options)


async def creditors_of(*cases: str) -> list[str]:
    result, _ = await fetch(answer(*cases))
    assert result.overview.creditors_unnamed == 0
    return sorted(party.name for party in result.overview.creditors)


@pytest.mark.parametrize("role", ["Intervenient", "Intimat", "Pârât"])
async def test_a_number_of_two_courts_does_not_mix_their_creditors(role):
    """Two courts can use one old number for cases that have nothing to do with each other."""
    found = await creditors_of(
        in_insolvency("Debitor", "BETA SRL", number="1/1999", court="TribunalulCLUJ"),
        in_insolvency(role, "GAMA SRL", number="1/1999", court="TribunalulIASI"),
    )
    assert found == ["BETA SRL"]


@pytest.mark.parametrize("role", ["Debitor", "Intimat", "Apelant", "Recurent", "Pârât"])
@pytest.mark.parametrize(
    ("number", "court"),
    [
        # At the same court, whatever the number.
        ("1/1999", "TribunalulCLUJ"),
        # A full number stands for one case at every court.
        ("1234/3/2025", "CurteadeApelCLUJ"),
        ("1234/3/2025/a1", "CurteadeApelCLUJ"),
    ],
)
async def test_creditors_come_from_every_record_of_the_case(role, number, court):
    found = await creditors_of(
        in_insolvency("Debitor", "BETA SRL", number=number, court="TribunalulCLUJ"),
        in_insolvency(role, "GAMA SRL", number=number, court=court, stage="Apel"),
    )
    assert found == ["BETA SRL", "GAMA SRL"]


async def test_a_creditor_that_enforces_a_debt_sues():
    result, _ = await fetch(answer(at("Fond", "Debitor", others=[("BETA SRL", "Creditor")])))
    assert [party.name for party in result.overview.suing] == ["BETA SRL"]
    assert result.overview.creditors == []


@pytest.mark.parametrize(
    "others",
    [
        [("BETA SRL", "Reclamant - Pârât")],
        [("BETA SRL", "Reclamant"), ("BETA SRL", "Pârât")],
        [("BETA SRL", "Reclamant"), ("GAMA SRL", "Pârât")],
    ],
)
async def test_a_party_on_both_sides_sues_a_company_that_only_defends_itself(others):
    result, _ = await fetch(answer(at("Fond", "Pârât", others=others)))
    assert [party.name for party in result.overview.suing] == ["BETA SRL"]
    assert result.overview.suing_unnamed == 0


async def test_cases_without_a_named_party_are_counted():
    others = [("DELTA SPRL", "Administrator judiciar")]
    result, _ = await fetch(
        answer(
            at("Fond", "Pârât", number="1/1", others=[("BETA SRL", "Intervenient")]),
            at("Fond", "Pârât", number="2/1", others=[("BETA SRL", "Reclamant")]),
            at("Fond", "Reclamant", number="3/1"),
            at("Fond", "Debitor", number="4/1", category="Faliment", others=others),
        )
    )
    assert [party.name for party in result.overview.suing] == ["BETA SRL"]
    # In the own insolvency nobody is named at all, neither as a creditor nor otherwise.
    assert (result.overview.suing_unnamed, result.overview.creditors_unnamed) == (2, 1)


async def test_the_company_never_sues_itself():
    itself = ["ALFA SRL prin lichidator BETA SPRL", "SC ALFA SRL", "ALFA SRL CLUJ", "SOCIETATEA ALFA SRL"]
    parties = [("ALFA SRL", "Pârât"), *((name, "Reclamant") for name in itself)]
    result, _ = await fetch(answer(case(parties=parties)))
    # Its own role on both sides is unclear, so it takes a second case to look for the similar names.
    other, _ = await fetch(answer(case(parties=[parties[0], *parties[3:]])))
    assert result.overview.suing == other.overview.suing == []
    assert (other.overview.suing_left_out, other.overview.suing_unnamed) == (2, 1)


async def test_an_owner_with_the_name_of_the_company_is_named_only_as_a_claimant():
    owner = "Alfa prin avocat ALTUL"
    against, _ = await fetch(answer(at("Fond", "Pârât", others=[(owner, "Reclamant")])))
    assert [party.name for party in against.overview.suing] == ["Alfa"]
    assert against.overview.suing_left_out == 0

    status, _ = await fetch(answer(at("Fond", "Pârât", others=[("ALFA - în insolvenţă", "Reclamant")])))
    assert (status.overview.suing, status.overview.suing_left_out) == ([], 1)

    others = [(owner, "Creditor"), (owner, "Reclamant")]
    own, _ = await fetch(answer(at("Fond", "Debitor", category="Faliment", others=others)))
    assert own.overview.suing == own.overview.creditors == []
    assert (own.overview.suing_left_out, own.overview.creditors_left_out) == (1, 1)


async def test_a_filing_date_in_the_future_is_not_the_latest():
    others = [("BETA SRL", "Reclamant")]
    result, _ = await fetch(
        answer(
            at("Fond", "Pârât", number="1/1", day="2062-01-01", others=others),
            at("Fond", "Pârât", number="2/1", day="2026-01-01", others=others),
        )
    )
    assert result.overview.suing == [CourtParty("BETA SRL", 2, date(2026, 1, 1))]


async def test_at_most_a_hundred_are_named_those_with_most_cases_first():
    cases = [
        at("Fond", "Pârât", number=f"{party}/{n}", others=[(f"FIRMA {party:03} SRL", "Reclamant")])
        for party in range(1, 104)
        for n in range(2 if party == 103 else 1)
    ]
    result, _ = await fetch(answer(*cases))
    names = [party.name for party in result.overview.suing]
    assert names == ["FIRMA 103 SRL", *(f"FIRMA {n:03} SRL" for n in range(1, 100))]
    assert result.overview.suing_more == 3


async def test_at_most_a_hundred_creditors_are_named():
    others = [(f"FIRMA {party:03} SRL", "Creditor") for party in range(1, 104)]
    result, _ = await fetch(answer(at("Fond", "Debitor", category="Faliment", others=others)))
    assert (len(result.overview.creditors), result.overview.creditors_more) == (100, 3)


async def test_a_partial_answer_has_an_overview_too():
    result, _ = await fetch_large(lambda start: answer(at("Fond", "Pârât", day=start, number=start)))
    assert result.partial and groups(result) == {"against": 37}


def test_an_overview_survives_being_stored():
    stored = '{"source": "courts", "status": "ok", "facts": []}'
    assert SourceResult.model_validate_json(stored).overview is None
