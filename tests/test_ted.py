import asyncio
import json
from datetime import date

import httpx
import pytest

from company_check.models import Award
from company_check.sources import common, ted

CUI = 14399840
URL = "https://api.ted.europa.eu/v3/notices/search"
PAGE = "https://ted.europa.eu/en/notice/-/detail/"


def notice(number=1, published="2025-03-04Z", buyer="COMUNA EXEMPLU", winners=((str(CUI), "ROU"),), **changed) -> dict:
    return {
        "publication-number": f"{number}-2025",
        "publication-date": published,
        "buyer-name": {"ron": [buyer]},
        "winner-identifier": [identifier for identifier, _ in winners],
        "winner-country": [country for _, country in winners],
        "links": {"html": {"ENG": "https://elsewhere.example"}},
    } | changed


def answer(*notices, total=None, **changed) -> dict:
    total = len(notices) if total is None else total
    return {
        "notices": list(notices),
        "totalNoticeCount": total,
        "iterationNextToken": None,
        "timedOut": False,
    } | changed


async def fetch(*outcomes):
    """The result when TED answers in this way, the last one again and again, and the requests made."""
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
        return await ted.fetch_tenders(client, CUI), requests


async def test_asks_for_every_way_to_write_the_number_and_only_for_romanian_winners():
    _, (request,) = await fetch(answer())

    assert (request.method, str(request.url)) == ("POST", URL)
    sent = json.loads(request.content)
    assert sent["query"] == (
        'winner-identifier IN (14399840 RO14399840 "RO 14399840") AND winner-country=ROU SORT BY publication-date DESC'
    )
    assert (sent["limit"], sent["page"]) == (250, 1)
    # The names of the winners and the values of the whole tender are of no use, so they are not asked for.
    assert sorted(sent["fields"]) == [
        "buyer-name",
        "publication-date",
        "publication-number",
        "winner-country",
        "winner-identifier",
    ]


async def test_the_notices_are_counted_and_the_newest_listed_without_a_value():
    result, _ = await fetch(
        answer(
            notice(1, "2025-03-04Z"),
            notice(3, "2026-10-30+01:00", buyer="ORAȘUL EXEMPLU"),
            notice(2, "2025-12-31+02:00"),
        )
    )

    assert (result.source, result.status, result.partial, result.facts) == ("tenders", "ok", False, [])
    assert result.url == "https://ted.europa.eu" and result.retrieved_at.tzinfo and result.as_of
    awards = result.awards
    assert (awards.contracts, awards.frameworks, awards.call_offs, awards.buyers, awards.more) == (3, 0, 0, 2, False)
    assert awards.newest == [
        Award("ORAȘUL EXEMPLU", date(2026, 10, 30), None, "", "notice", f"{PAGE}3-2025"),
        Award("COMUNA EXEMPLU", date(2025, 12, 31), None, "", "notice", f"{PAGE}2-2025"),
        Award("COMUNA EXEMPLU", date(2025, 3, 4), None, "", "notice", f"{PAGE}1-2025"),
    ]


async def test_at_most_ten_are_listed():
    result, _ = await fetch(answer(*(notice(n) for n in range(1, 31))))
    assert (result.awards.contracts, len(result.awards.newest), result.awards.more) == (30, 10, False)


def listed(identifiers, countries) -> dict:
    return notice(**{"winner-identifier": identifiers, "winner-country": countries})


@pytest.mark.parametrize(
    ("identifiers", "countries"),
    [
        (["PL123", f"RO {CUI}"], ["POL", "ROU"]),
        ([f"ro{CUI}", str(CUI)], ["ROU", "EST"]),
        ([f" r  {CUI} ", "1590082"], ["ROU", "ROU"]),
        # Which country is whose cannot be told, but the number is written as a Romanian one.
        ([f"RO {CUI}"], ["EST", "ROU"]),
        ([f"Ro{CUI}"], []),
        # No winner is from elsewhere.
        ([str(CUI), "1590082"], ["ROU"]),
    ],
)
async def test_a_notice_that_is_certainly_the_companys_is_counted(identifiers, countries):
    result, _ = await fetch(answer(listed(identifiers, countries)))

    awards = result.awards
    assert (result.status, result.partial, awards.contracts, awards.more, awards.unmatched) == (
        "ok",
        False,
        1,
        False,
        0,
    )


@pytest.mark.parametrize(
    ("identifiers", "countries"),
    [
        # The number is that of a winner from elsewhere, and the Romanian winner is another company.
        ([str(CUI), "RO1590082"], ["EST", "ROU"]),
        ([f"HRB 77 {CUI}", "1590082"], ["DEU", "ROU"]),
        ([f"PL {CUI}", "1590082"], ["ROU"]),
    ],
)
async def test_a_notice_that_clearly_belongs_to_someone_else_is_dropped(identifiers, countries):
    result, _ = await fetch(answer(listed(identifiers, countries)))

    awards = result.awards
    assert (result.status, result.partial, awards.contracts, awards.more) == ("not_found", False, 0, False)
    assert awards.unmatched == 0


@pytest.mark.parametrize(
    ("identifiers", "countries"),
    [
        ([str(CUI)], ["EST", "ROU"]),
        ([str(CUI), "1590082"], ["EST", "ROU", "ROU"]),
        ([str(CUI)], []),
        # The search found it, but the number is not there, or only as a part of something else.
        (["1590082"], ["ROU"]),
        ([], ["ROU"]),
        ([f"J40/{CUI}"], ["ROU"]),
        ([f"HRB 77 {CUI}"], ["DEU", "ROU"]),
        # Two answers in one.
        ([f"PL{CUI}"], ["ROU"]),
        (["1590082", f"RO{CUI}"], ["ROU", "POL"]),
        ([f"R {CUI}", "PL123"], ["POL", "ROU"]),
        # Something is missing.
        (None, ["ROU"]),
        ([str(CUI)], None),
        ([str(CUI), None], ["ROU", "ROU"]),
        ([f"RO{CUI}", "1590082"], ["ROU", None]),
    ],
)
async def test_a_notice_that_cannot_be_decided_is_not_counted_but_told(identifiers, countries):
    unclear = listed(identifiers, countries)

    result, _ = await fetch(answer(unclear))
    awards = result.awards
    assert (result.status, result.partial, awards.contracts, awards.newest) == ("not_found", True, 0, [])
    assert (awards.more, awards.unmatched) == (True, 1)

    # It costs the others nothing.
    result, _ = await fetch(answer(unclear, notice(2)))
    awards = result.awards
    assert (result.status, result.partial, awards.contracts, len(awards.newest)) == ("ok", False, 1, 1)
    assert (awards.more, awards.unmatched) == (True, 1)


async def test_more_notices_than_one_answer_has_make_the_count_a_minimum():
    foreign = notice(9, winners=((str(CUI), "EST"), ("1590082", "ROU")))

    result, _ = await fetch(answer(notice(1), foreign, total=300))
    assert (result.status, result.partial, result.awards.contracts, result.awards.more) == ("ok", False, 1, True)

    # None of those seen is the company's, but the others were not seen.
    result, _ = await fetch(answer(foreign, total=300))
    assert (result.status, result.partial, result.awards.contracts, result.awards.more) == ("not_found", True, 0, True)


async def test_a_search_that_ran_out_of_time_is_partial():
    result, _ = await fetch(answer(notice(), timedOut=True))
    assert (result.status, result.partial, result.awards.more) == ("ok", True, True)


async def test_nothing_found():
    result, _ = await fetch(answer())
    assert (result.status, result.partial, result.awards.contracts, result.awards.newest) == ("not_found", False, 0, [])
    assert result.url and result.retrieved_at


@pytest.mark.parametrize(
    ("names", "buyer"),
    [
        ({"eng": ["TOWN"], "ron": ["ORAȘ"]}, "ORAȘ"),
        ({"fra": ["VILLE"], "eng": ["TOWN"]}, "TOWN"),
        ({"fra": ["VILLE"]}, "VILLE"),
        ({"ron": ["UNU", "DOI", "UNU"]}, "UNU, DOI"),
        ({"ron": "ORAȘ"}, "ORAȘ"),
        ({"ron": ["A\x00B\n"]}, "A B"),
        ({"ron": ["W" * 5000]}, "W" * 300),
        ({}, ""),
        (None, ""),
        ("x", ""),
        ({"ron": [None]}, ""),
    ],
)
async def test_the_name_of_the_buyer(names, buyer):
    result, _ = await fetch(answer(notice(**{"buyer-name": names})))
    assert result.awards.newest[0].buyer == buyer


@pytest.mark.parametrize(
    "outcome",
    [
        # Contradictions, not answers.
        answer(total=5),
        answer(timedOut=True),
        # Another layout.
        {"notices": []},
        {"message": "SECRET_WORDS"},
        [],
        answer({"publication-number": "1-2025"}),
        answer(notice(**{"publication-number": "../SECRET_WORDS"})),
        answer(notice(published="SECRET_WORDS")),
        answer(notice(published="2025-13-41Z")),
        answer(notice(published=None)),
        httpx.Response(200, text="<html>SECRET_WORDS</html>"),
        httpx.Response(400, json={"message": "SECRET_WORDS"}),
        httpx.Response(500),
        httpx.ConnectTimeout("SECRET_WORDS"),
    ],
)
async def test_without_a_clear_answer_it_failed(outcome, caplog):
    result, _ = await fetch(outcome)

    assert (result.source, result.status, result.awards) == ("tenders", "failed", None)
    assert "tenders fetch failed" in caplog.text and "SECRET_WORDS" not in caplog.text and "EXEMPLU" not in caplog.text


async def test_a_server_error_is_tried_once_more():
    result, requests = await fetch(httpx.Response(500), answer(notice()))
    assert (result.status, len(requests)) == ("ok", 2)


async def test_a_server_that_sends_a_little_now_and_then_is_given_up(monkeypatch, caplog):
    monkeypatch.setattr(common, "LIVE_TIMEOUT_SECONDS", 0.2)

    async def trickle():
        while True:
            yield b" "
            await asyncio.sleep(0.01)

    result, requests = await asyncio.wait_for(fetch(httpx.Response(200, content=trickle())), 5)

    assert (result.source, result.status, result.awards, len(requests)) == ("tenders", "failed", None, 1)
    assert "tenders fetch failed: TimeoutError" in caplog.text


async def test_a_silent_server_is_not_asked_again():
    result, requests = await fetch(httpx.ReadTimeout("x"), answer(notice()))
    assert (result.status, len(requests)) == ("failed", 1)
