"""A watch followed over many days: what its user is told on each."""

from datetime import timedelta

import pytest
from facts import company, courts, creditor_case, own_case, registry
from fakes import CUI, NOW
from test_watch import healthy_results, make, numbered

from company_check import messages
from company_check.models import Refusal, Report, SourceResult
from company_check.texts import TEXTS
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


def heard(baseline: Report, days: list) -> list[tuple]:
    """Follow the baseline through `days`, each a day number and what was found: what was checked and what is told.

    What was found is the changes to a healthy report, a refusal, or None for a check that raised.
    """
    gone, gaps, told_on = False, {}, []
    for day, found in days:
        outcome = found if found is None or isinstance(found, Refusal) else on_day(day, **found)
        news = follow(baseline, outcome, gone, gaps, (NOW + timedelta(days=day)).date())
        baseline, gone, gaps = news.baseline or baseline, news.gone, news.gaps
        told_on.append((outcome, news.changes))
    return told_on


def told(baseline: Report, days: list) -> list[list[tuple]]:
    """The changes told on each day, complete."""
    return [[(change.kind, *change.values) for change in changes] for _, changes in heard(baseline, days)]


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


def said(kind: str, case: dict) -> tuple:
    return (kind, case["number"], case["court"], case["category"], case["date"])


def new(case: dict) -> tuple:
    return said("new_case", case)


def found(case: dict) -> tuple:
    return said("found_case", case)


def since(day: int) -> tuple:
    return ("unchecked", (NOW + timedelta(days=day)).date().isoformat())


RAISED = ("flag_raised", "insolvency_case")
PARTLY = ("partly_monitored", "courts")
NOT_OWN = INSOLVENT | {"insolvency": "other"}
BACKLOG = numbered("5/1/2024", "2024-05-05")
CUT = {"courts": counted(courts(OLD), 25)}


def quiet(days: int) -> list:
    return [[] for _ in range(days)]


SEQUENCES = {
    "ok, partial with a case, partial with an older case, ok": (
        cases(OLD),
        [(10, partial(FIRST)), (20, partial(LATE)), (30, cases(OLD, FIRST, LATE))],
        [[new(FIRST)], [new(LATE), PARTLY], []],
    ),
    "the older case appears only when the check is complete again": (
        cases(OLD),
        [(10, partial(FIRST)), (20, partial(FIRST)), (30, cases(OLD, FIRST, LATE))],
        [[new(FIRST)], [PARTLY], [new(LATE)]],
    ),
    "a late case shown first by a partial result, then a complete one": (
        cases(OLD),
        [(10, partial(LATE)), (11, cases(OLD, LATE)), (12, cases(OLD, LATE))],
        [[new(LATE)], [], []],
    ),
    "a late case shown first by a partial result, then only partial ones": (
        cases(OLD),
        [(day, partial(LATE)) for day in range(10, 19)],
        [[new(LATE)], *quiet(5), [PARTLY], *quiet(2)],
    ),
    "a late case and a list cut short, then only partial results": (
        CUT,
        [(10, partial(LATE, BACKLOG)), (11, partial(LATE, BACKLOG))],
        [[new(LATE)], []],
    ),
    "an own insolvency case that comes late is new, not found": (
        cases(OLD),
        [(10, partial(FIRST)), (20, partial(LATE_OWN))],
        [[new(FIRST)], [RAISED, new(LATE_OWN), PARTLY]],
    ),
    "an own insolvency case and an old case: present, absent, present": (
        cases(OLD, INSOLVENT, unclear_insolvencies=2),
        [(1, cases()), (2, cases(OLD, INSOLVENT, unclear_insolvencies=2)), (3, cases()), (4, cases(OLD, INSOLVENT))],
        quiet(4),
    ),
    "a case that stops and starts being listed as the company's own": (
        cases(INSOLVENT),
        [(1, cases(NOT_OWN)), (2, cases(INSOLVENT)), (3, partial(NOT_OWN)), (4, cases()), (5, cases(NOT_OWN))],
        quiet(5),
    ),
    "a case that was never there is still told after an empty answer": (
        cases(OLD),
        [(1, cases()), (2, cases(OLD, FIRST))],
        [[], [new(FIRST)]],
    ),
    "more than twenty own insolvency cases take turns in the list": (
        owned(range(1, 21)),
        [(1, owned(range(6, 26))), (2, owned(range(1, 21))), (3, owned(range(6, 26)))],
        [[found(own_case("2025-05-05", f"{n}/3/2025")) for n in range(21, 26)], [], []],
    ),
    "the registration status is blank for a day": (
        DEREGISTERED,
        [(1, BLANK), (2, DEREGISTERED)],
        quiet(2),
    ),
    "not found, then found": (
        {},
        [(1, NOT_FOUND), (2, NOT_FOUND), (3, UNAVAILABLE), (4, {}), (5, {}), (6, NOT_FOUND)],
        [[("company_gone",)], [], [], [("found_again",)], [], [("company_gone",)]],
    ),
    "a source that stays incomplete is mentioned once a week later": (
        cases(OLD),
        [(day, BROKEN) for day in range(1, 10)],
        [*quiet(6), [("not_monitored", "courts")], *quiet(2)],
    ),
    "a complete check starts the week again": (
        cases(OLD),
        [(1, BROKEN), (6, BROKEN), (7, cases(OLD)), (8, partial()), (13, BROKEN), (14, partial()), (15, BROKEN)],
        [*quiet(5), [PARTLY], []],
    ),
    "unavailable for ten days, ok, and unavailable again": (
        {},
        [*((day, UNAVAILABLE) for day in range(1, 11)), (11, {}), *((day, UNAVAILABLE) for day in range(12, 19))],
        [*quiet(6), [since(1)], *quiet(3), [], *quiet(6), [since(12)]],
    ),
    "the check raises for eight days": (
        {},
        [(day, None) for day in range(1, 9)],
        [*quiet(6), [since(1)], []],
    ),
    "the daily limit keeps the company from being checked": (
        {},
        [(day, Refusal(reason="daily_limit")) for day in range(1, 9)],
        [*quiet(6), [since(1)], []],
    ),
    "not found in between starts the week again": (
        {},
        [(1, UNAVAILABLE), (6, NOT_FOUND), (7, UNAVAILABLE), (8, UNAVAILABLE)],
        [[], [("company_gone",)], [], []],
    ),
}


@pytest.mark.parametrize(("start", "days", "expected"), SEQUENCES.values(), ids=SEQUENCES)
def test_what_is_told_day_by_day(start, days, expected):
    assert told(on_day(0, **start), days) == expected


@pytest.mark.parametrize("partial_from_the_start", [True, False])
def test_the_date_of_the_last_complete_check_stays_in_the_baseline(partial_from_the_start):
    start = on_day(0, **cases(OLD, partial=partial_from_the_start))

    news = follow(start, on_day(10, **partial(FIRST)), False, {}, NOW.date())

    result = next(r for r in news.baseline.results if r.source == "courts")
    assert {f.as_of for f in result.facts if f.key == "case_count"} == {NOW.date()}


def test_a_case_that_is_not_told_stays_out_of_the_baseline():
    start = on_day(0, **CUT)

    news = follow(start, on_day(1, **partial(BACKLOG)), False, {}, NOW.date())

    result = next(r for r in news.baseline.results if r.source == "courts")
    assert [f.value for f in result.facts if f.key == "case_number"] == [OLD["number"]]


def test_old_ordinary_cases_that_are_no_longer_listed_are_forgotten():
    ancient, ancient_own = numbered("8/1/2020", "2020-01-01"), own_case("2020-01-01", "9/1/2020")
    start = on_day(0, **cases(OLD, ancient, ancient_own))

    news = follow(start, on_day(1, **cases()), False, {}, NOW.date())

    result = next(r for r in news.baseline.results if r.source == "courts")
    listed = sorted(f.value for f in result.facts if f.key == "case_number")
    assert listed == sorted([OLD["number"], ancient_own["number"]])


BULLETS = {
    "en": [
        "• New court case: 2/1/2026 · Tribunalul Cluj · Faliment · 28 December 2026",
        "• court cases: not checked in full for 7 days, so currently only partly monitored.",
    ],
    "ro": [
        "• Dosar nou în instanță: 2/1/2026 · Tribunalul Cluj · Faliment · 28.12.2026",
        "• Dosarele din instanțe: fără verificare completă de 7 zile, deci momentan sunt monitorizate doar parțial.",
    ],
}
UNCHECKED = {
    "en": [
        "<code>EXEMPLU SRL</code>",
        "CUI <code>14399840</code>",
        "This company could not be checked since 24 December 2026, so it is currently not monitored.",
        "",
        "Informational only. Based on public data; verify before deciding.",
    ],
    "ro": [
        "<code>EXEMPLU SRL</code>",
        "CUI <code>14399840</code>",
        "Această companie nu a putut fi verificată din 24.12.2026, deci momentan nu este monitorizată.",
        "",
        TEXTS["ro"]["report.disclaimer"],
    ],
}


@pytest.mark.parametrize("lang", ["en", "ro"])
def test_the_messages_of_a_week_of_partial_results(lang):
    start = on_day(0, **cases(OLD))

    told_on = heard(start, [(10, partial(LATE)), (16, partial(LATE))])

    lines = [messages.change_lines(outcome, changes, lang) for outcome, changes in told_on]
    bullets = [line.replace("\u2060", "") for message in lines for line in message if line.startswith("•")]
    assert [b.casefold() for b in bullets] == [b.casefold() for b in BULLETS[lang]]


@pytest.mark.parametrize("lang", ["en", "ro"])
def test_the_message_about_a_company_that_cannot_be_checked(lang):
    (*_, (_, changes)) = heard(on_day(0), [(day, UNAVAILABLE) for day in range(1, 8)])

    (change,) = changes
    assert messages.unchecked_lines("EXEMPLU SRL", CUI, change.values[0], lang) == UNCHECKED[lang]
