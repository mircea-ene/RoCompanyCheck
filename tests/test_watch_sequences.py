"""A watch followed over many days: what its user is told on each."""

from datetime import timedelta

import pytest
from facts import company, courts, creditor_case, own_case, registry
from fakes import NOW
from test_watch import healthy_results, make, numbered

from company_check.models import Refusal, Report, SourceResult
from company_check.watch import follow


def on_day(day: int, **changed) -> Report:
    """The report made `day` days after the watch began, its court data dated then."""
    moment = NOW + timedelta(days=day)
    results = [
        r.model_copy(update={"facts": [f.model_copy(update={"as_of": moment.date()}) for f in r.facts]})
        if r.source == "courts"
        else r
        for r in healthy_results(**changed)
    ]
    return make(results, created_at=moment)


def told(baseline: Report, days: list) -> list[list[tuple]]:
    """Follow the baseline through `days`, each a day number and what was found, and list what each day tells."""
    gone, gaps, messages = False, {}, []
    for day, found in days:
        outcome = found if isinstance(found, Refusal) else on_day(day, **found)
        news = follow(baseline, outcome, gone, gaps)
        baseline, gone, gaps = news.baseline or baseline, news.gone, news.gaps
        messages.append(sorted((change.kind, *change.values[:1]) for change in news.changes))
    return messages


def cases(*listed, partial=False, **counts) -> dict:
    return {"courts": courts(*listed, partial=partial, **counts)}


def partial(*listed) -> dict:
    return cases(*listed, partial=True)


def counted(result: SourceResult, total: int) -> SourceResult:
    """A list of cases cut short: it counts more than it gives."""
    facts = [f.model_copy(update={"value": total}) if f.key == "case_count" else f for f in result.facts]
    return result.model_copy(update={"facts": facts})


def owned(numbers: range) -> dict:
    listed = [own_case("2025-05-05", f"{n}/3/2025") for n in numbers]
    return {"courts": counted(courts(*listed), 25)}


OLD = creditor_case("2025-05-05")
FIRST = numbered("1/1/2027", "2027-01-01")
LATE = numbered("2/1/2026", "2026-12-28")
LATE_OWN = own_case("2026-12-28", "3/1/2026")
INSOLVENT = own_case("2025-06-06", "4/1/2025")
NOT_FOUND = Refusal(reason="not_found")
UNAVAILABLE = Refusal(reason="unavailable")
DEREGISTERED = {"anaf_company": company(registration_status="RADIERE din data 01.02.2025"), "registry": registry()}
BLANK = {"anaf_company": company(registration_status=None), "registry": registry()}
BROKEN = {"courts": SourceResult(source="courts", status="failed", facts=[])}


def new(case: dict) -> tuple:
    return ("new_case", case["number"])


def found(case: dict) -> tuple:
    return ("found_case", case["number"])


SEQUENCES = {
    "ok, partial with a case, partial with an older case, ok": (
        cases(OLD),
        [(10, partial(FIRST)), (20, partial(LATE)), (30, cases(OLD, FIRST, LATE))],
        [[new(FIRST)], [new(LATE), ("not_monitored", "courts")], []],
    ),
    "the older case appears only when the check is complete again": (
        cases(OLD),
        [(10, partial(FIRST)), (20, partial(FIRST)), (30, cases(OLD, FIRST, LATE))],
        [[new(FIRST)], [("not_monitored", "courts")], [new(LATE)]],
    ),
    "an own insolvency case that comes late is new, not found": (
        cases(OLD),
        [(10, partial(FIRST)), (20, partial(LATE_OWN))],
        [[new(FIRST)], [("flag_raised", "insolvency_case"), new(LATE_OWN), ("not_monitored", "courts")]],
    ),
    "an own insolvency case and an old case: present, absent, present": (
        cases(OLD, INSOLVENT, unclear_insolvencies=2),
        [(1, cases()), (2, cases(OLD, INSOLVENT, unclear_insolvencies=2)), (3, cases()), (4, cases(OLD, INSOLVENT))],
        [[], [], [], []],
    ),
    "a case that was never there is still told after an empty answer": (
        cases(OLD),
        [(1, cases()), (2, cases(OLD, FIRST))],
        [[], [new(FIRST)]],
    ),
    "more than twenty own insolvency cases take turns in the list": (
        owned(range(1, 21)),
        [(1, owned(range(6, 26))), (2, owned(range(1, 21))), (3, owned(range(6, 26)))],
        [sorted(("found_case", f"{n}/3/2025") for n in range(21, 26)), [], []],
    ),
    "the registration status is blank for a day": (
        DEREGISTERED,
        [(1, BLANK), (2, DEREGISTERED)],
        [[], []],
    ),
    "not found, then found": (
        {},
        [(1, NOT_FOUND), (2, NOT_FOUND), (3, UNAVAILABLE), (4, {}), (5, {}), (6, NOT_FOUND)],
        [[("company_gone",)], [], [], [("found_again",)], [], [("company_gone",)]],
    ),
    "a source that stays incomplete is mentioned once a week later": (
        cases(OLD),
        [(day, BROKEN) for day in range(1, 10)],
        [[], [], [], [], [], [], [("not_monitored", "courts")], [], []],
    ),
    "a complete check starts the week again": (
        cases(OLD),
        [(1, BROKEN), (6, BROKEN), (7, cases(OLD)), (8, partial()), (13, BROKEN), (14, partial()), (15, BROKEN)],
        [[], [], [], [], [], [("not_monitored", "courts")], []],
    ),
}


@pytest.mark.parametrize(("start", "days", "expected"), SEQUENCES.values(), ids=SEQUENCES)
def test_what_is_told_day_by_day(start, days, expected):
    assert told(on_day(0, **start), days) == expected


@pytest.mark.parametrize("partial_from_the_start", [True, False])
def test_the_date_of_the_last_complete_check_stays_in_the_baseline(partial_from_the_start):
    start = on_day(0, **cases(OLD, partial=partial_from_the_start))

    news = follow(start, on_day(10, **partial(FIRST)), False, {})

    result = next(r for r in news.baseline.results if r.source == "courts")
    assert {f.as_of for f in result.facts if f.key == "case_count"} == {NOW.date()}
