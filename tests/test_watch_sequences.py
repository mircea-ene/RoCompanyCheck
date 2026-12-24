"""A watch followed over many days: what its user is told on each."""

import re
from datetime import date, timedelta

import pytest
from facts import company, courts, creditor_case, own_case, registry
from fakes import CUI, NOW
from test_watch import healthy_results, make, numbered

from company_check import messages
from company_check.models import Refusal, Report, SourceResult
from company_check.texts import TEXTS
from company_check.watch import Change, Memory, Watched, begin, follow


def on_day(day: int, name: str = "EXEMPLU SRL", **changed) -> Report:
    """The report made `day` days after the watch began, its court data dated then."""
    moment = NOW + timedelta(days=day)
    results = [
        r.model_copy(update={"facts": [f.model_copy(update={"as_of": moment.date()}) for f in r.facts]})
        if r.source == "courts"
        else r
        for r in healthy_results(**changed)
    ]
    return make(results, name=name, created_at=moment)


def heard(baseline: Report, days: list) -> list[tuple]:
    """Follow the baseline through `days`, each a day number and what was found: what was checked and what is told.

    What was found is the changes to a healthy report, a refusal, or None for a check that raised.
    """
    watched, told_on = Watched(baseline, begin(baseline, NOW.date())), []
    for day, found in days:
        outcome = found if found is None or isinstance(found, Refusal) else on_day(day, **found)
        changes, after = follow(watched, outcome, (NOW + timedelta(days=day)).date())
        # As it is stored between two checks.
        watched = after._replace(memory=Memory.model_validate_json(after.memory.model_dump_json()))
        told_on.append((outcome, changes))
    return told_on


def told(baseline: Report, days: list) -> list[list[tuple]]:
    """The changes told on each day, complete."""
    return [[(change.kind, *change.values) for change in changes] for _, changes in heard(baseline, days)]


def cases(*listed, partial=False, **counts) -> dict:
    return {"courts": courts(*listed, partial=partial, **counts)}


def partial(*listed) -> dict:
    return cases(*listed, partial=True)


OLD = creditor_case("2025-05-05")
FIRST = numbered("1/1/2027", "2027-01-01")
LATE = numbered("2/1/2026", "2026-12-28")
LATE_OWN = own_case("2026-12-28", "3/1/2026")
UNDATED = numbered("8/8/2026", "")
INSOLVENT = own_case("2025-06-06", "4/1/2025")
NOT_FOUND = Refusal(reason="not_found")
UNAVAILABLE = Refusal(reason="unavailable")
DEREGISTERED = {"anaf_company": company(registration_status="RADIERE din data 01.02.2025"), "registry": registry()}
BLANK = {"anaf_company": company(registration_status=None), "registry": registry()}
UNTOLD_REGISTRY = {"registry": SourceResult(source="registry", status="failed", facts=[])}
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
FULLY = ("fully_monitored", "courts")
FAILED = ("not_monitored", "courts")
FIRST_CHECK = ("first_check", "courts")
NOT_OWN = INSOLVENT | {"insolvency": "other"}
BACKLOG = numbered("5/1/2024", "2024-05-05")
MANY_OWN = [own_case("2025-05-05", f"{n}/3/2025") for n in range(1, 27)]
SIX = [numbered(f"{month}/2/2026", f"2026-0{month}-10") for month in range(1, 7)]
TWELVE = [numbered(f"{n}/5/2026", "2026-12-24") for n in range(1, 13)]
RENAMED = {"name": "ALT NUME SRL"}
RENAMING = [("name", "EXEMPLU SRL", "ALT NUME SRL"), ("courts_renamed",)]


def quiet(days: int) -> list:
    return [[] for _ in range(days)]


SEQUENCES = {
    "ok, partial with a case, partial with an older case, ok": (
        cases(OLD),
        [(10, partial(FIRST)), (20, partial(LATE)), (30, cases(OLD, FIRST, LATE))],
        [[new(FIRST)], [new(LATE), PARTLY], [FULLY]],
    ),
    "the older case appears only when the check is complete again": (
        cases(OLD),
        [(10, partial(FIRST)), (20, partial(FIRST)), (30, cases(OLD, FIRST, LATE))],
        [[new(FIRST)], [PARTLY], [new(LATE), FULLY]],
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
    "a late case and old ones beyond the end of the list": (
        cases(*MANY_OWN, BACKLOG),
        [(10, partial(LATE, BACKLOG)), (11, partial(LATE, BACKLOG))],
        [[new(LATE)], []],
    ),
    "only own insolvency cases are listed, then a partial result shows ordinary ones that were there": (
        cases(*MANY_OWN, *SIX),
        [(1, partial(*SIX)), (2, partial(*MANY_OWN[20:], *SIX)), (3, cases(*MANY_OWN, *SIX))],
        quiet(3),
    ),
    "ordinary cases that a full check did not have are found, not new": (
        cases(*MANY_OWN),
        [(1, partial(*SIX)), (2, partial(*SIX))],
        [[found(case) for case in SIX], []],
    ),
    "a case filed before a later full check is found, not new": (
        cases(OLD),
        [(10, cases(OLD)), (11, cases(OLD, LATE)), (12, cases(OLD, LATE, FIRST))],
        [[], [found(LATE)], [found(FIRST)]],
    ),
    "a case without a date is found, once": (
        cases(OLD),
        [(1, cases(OLD, UNDATED)), (2, cases(OLD, UNDATED))],
        [[found(UNDATED)], []],
    ),
    "a case without a date is told even before the first full check": (
        partial(OLD),
        [(1, partial(OLD, UNDATED)), (2, cases(OLD, UNDATED))],
        [[found(UNDATED)], [FIRST_CHECK]],
    ),
    "a source that goes from partial to failed is told again": (
        cases(OLD),
        [*((day, partial()) for day in range(1, 10)), *((day, BROKEN) for day in range(10, 20)), (20, partial())],
        [*quiet(6), [PARTLY], *quiet(2), *quiet(6), [FAILED], *quiet(3), []],
    ),
    "a source that goes back and forth between partial and failed is told once": (
        cases(OLD),
        [(day, partial() if day % 2 else BROKEN) for day in range(1, 20)],
        [*quiet(6), [PARTLY], *quiet(12)],
    ),
    "partial from the start, then failed, then full": (
        partial(OLD),
        [*((day, BROKEN) for day in range(1, 10)), (10, cases(OLD)), (11, cases(OLD))],
        [*quiet(6), [FAILED], *quiet(2), [FIRST_CHECK], []],
    ),
    "failed from the start, told nothing more until it is full": (
        BROKEN,
        [*((day, BROKEN) for day in range(1, 10)), (10, partial()), (11, cases())],
        [*quiet(9), [], [FIRST_CHECK]],
    ),
    "failed at the start: a partial answer tells what was filed since, a full one counts the rest": (
        BROKEN,
        [(10, partial(LATE, OLD)), (11, cases(LATE, OLD, *SIX)), (12, cases(LATE, OLD, *SIX, BACKLOG))],
        [[new(LATE)], [FIRST_CHECK, ("older_cases", 6)], [found(BACKLOG)]],
    ),
    "failed at the start, then an own insolvency case from before": (
        BROKEN,
        [(1, partial(INSOLVENT)), (2, cases(INSOLVENT, OLD))],
        [[RAISED, found(INSOLVENT)], [FIRST_CHECK, ("older_cases", 1)]],
    ),
    "failed again after a full check": (
        cases(OLD),
        [*((day, BROKEN) for day in range(1, 8)), (8, cases(OLD)), (9, cases(OLD))],
        [*quiet(6), [FAILED], [FULLY], []],
    ),
    "one message lists ten cases": (
        cases(),
        [(1, cases(INSOLVENT, *TWELVE)), (2, cases(INSOLVENT, *TWELVE))],
        [[RAISED, found(INSOLVENT), *map(new, TWELVE[:9]), ("more_cases", 3)], []],
    ),
    "a known case becomes an insolvency of the company": (
        cases(INSOLVENT, NOT_OWN | {"number": "6/1/2025"}),
        [(1, cases(INSOLVENT, INSOLVENT | {"number": "6/1/2025"})), (2, cases(NOT_OWN | {"number": "6/1/2025"}))],
        [[("own_case", "6/1/2025", *found(INSOLVENT)[2:])], []],
    ),
    "a new name starts the cases again": (
        cases(OLD),
        [
            (10, RENAMED | cases(LATE, INSOLVENT)),
            (11, RENAMED | cases(LATE, INSOLVENT, OLD)),
        ],
        [[*RENAMING, ("flag_present", "insolvency_case")], [found(OLD)]],
    ),
    "a new name on a day without court data": (
        cases(OLD),
        [
            (10, RENAMED | BROKEN),
            (11, RENAMED | partial(OLD, FIRST)),
            (30, RENAMED | cases(OLD, LATE, FIRST, numbered("7/1/2027", "2027-01-08"))),
        ],
        [RENAMING, [], [new(numbered("7/1/2027", "2027-01-08")), ("older_cases", 1)]],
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
        [(1, cases()), (10, cases(OLD, FIRST))],
        [[], [new(FIRST)]],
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
    "a registry number turns out to be shared, so its statuses say nothing": (
        {"registry": registry((1107, "insolvență"))},
        [(day, UNTOLD_REGISTRY) for day in range(1, 9)],
        [*quiet(6), [("not_monitored", "registry")], *quiet(1)],
    ),
    "a complete check starts the week again": (
        cases(OLD),
        [(1, BROKEN), (6, BROKEN), (7, cases(OLD)), (8, partial()), (13, BROKEN), (14, partial()), (15, BROKEN)],
        [*quiet(5), [PARTLY], []],
    ),
    "unavailable for ten days, ok, and unavailable again": (
        {},
        [*((day, UNAVAILABLE) for day in range(1, 11)), (11, {}), *((day, UNAVAILABLE) for day in range(12, 19))],
        [*quiet(6), [since(1)], *quiet(3), [("checked_again",)], *quiet(6), [since(12)]],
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
    "unavailable for a week while the company is known to be gone": (
        {},
        [(1, NOT_FOUND), *((day, UNAVAILABLE) for day in range(2, 9)), (9, NOT_FOUND), (10, NOT_FOUND)],
        [[("company_gone",)], *quiet(6), [since(2)], [("checked_again",), ("company_gone",)], []],
    ),
    "a source that is incomplete when the company becomes unavailable is still told in time": (
        cases(OLD),
        [*((day, BROKEN) for day in range(1, 4)), *((day, UNAVAILABLE) for day in range(4, 12)), (12, cases(OLD))],
        [*quiet(6), [FAILED], *quiet(2), [since(4)], [], [("checked_again",), FULLY]],
    ),
}


@pytest.mark.parametrize(("start", "days", "expected"), SEQUENCES.values(), ids=SEQUENCES)
def test_what_is_told_day_by_day(start, days, expected):
    assert told(on_day(0, **start), days) == expected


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
        "🔔 <b>About a company you watch</b>",
        "",
        "🏢 <b>EXEMPLU SRL</b>",
        "CUI <code>14399840</code>",
        "",
        "• This company could not be checked since 24 December 2026, so it is currently not monitored.",
        "",
        "<i>As of 30 December 2026 · Informational only. Based on public data; verify before deciding.</i>",
    ],
    "ro": [
        "🔔 <b>Despre o companie urmărită</b>",
        "",
        "🏢 <b>EXEMPLU SRL</b>",
        "CUI <code>14399840</code>",
        "",
        "• Această companie nu a putut fi verificată din 24.12.2026, deci momentan nu este monitorizată.",
        "",
        f"<i>La data de 30.12.2026 · {TEXTS['ro']['report.disclaimer']}</i>",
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

    assert messages.notice_lines("EXEMPLU SRL", CUI, changes, date(2026, 12, 30), lang) == UNCHECKED[lang]


@pytest.mark.parametrize(("lang", "dated"), [("en", "Checked on 30 December 2026"), ("ro", "Verificat la 30.12.2026")])
def test_the_message_about_a_company_that_is_gone_has_the_day_of_the_check(lang, dated):
    lines = messages.notice_lines("X", CUI, [Change("company_gone", ())], date(2026, 12, 30), lang)
    assert lines[-1] == f"<i>{dated} · {TEXTS[lang]['report.disclaimer']}</i>"


@pytest.mark.parametrize("kind", ["not_monitored", "partly_monitored"])
def test_sources_agree_with_what_is_said_of_them(kind):
    def told(source, lang="ro"):
        return messages.change_lines(on_day(0), [Change(kind, (source,))], lang)[5]

    for source in ("anaf_financials", "courts", "registry"):
        assert re.search("sunt monitorizate|nu sunt monitorizate", told(source))
    assert "este monitorizată" in told("anaf_company")
    assert told("courts", "en").endswith("monitored.")


NEW_BULLETS = {
    "en": [
        "Court case found, without a filing date: 8/8/2026 · Tribunalul Cluj · Faliment",
        "Court case now listed as an insolvency of the company itself: 4/1/2025 · Tribunalul București · Faliment",
        "More court cases, not listed here: 3",
        "Older court cases that were not known before, not listed here: 6",
        "This company can be checked again.",
        "Court cases: checked in full again.",
    ],
    "ro": [
        "Dosar găsit în instanță, fără data depunerii: 8/8/2026 · Tribunalul Cluj · Faliment",
        "Dosar care apare acum ca insolvență a companiei înseși: 4/1/2025 · Tribunalul București · Faliment",
        "Alte dosare din instanțe, neenumerate aici: 3",
        "Dosare mai vechi, necunoscute până acum și neenumerate aici: 6",
        "Această companie poate fi verificată din nou.",
        "Dosarele din instanțe: din nou cu verificare completă.",
    ],
}


@pytest.mark.parametrize("lang", ["en", "ro"])
def test_the_words_of_the_other_changes(lang):
    changes = [
        Change(*found(UNDATED)[:1], found(UNDATED)[1:]),
        Change("own_case", ("4/1/2025", "TribunalulBUCURESTI", "Faliment", "")),
        Change("more_cases", (3,)),
        Change("older_cases", (6,)),
        Change("checked_again", ()),
        Change("fully_monitored", ("courts",)),
    ]

    lines = messages.change_lines(on_day(0), changes, lang)

    bullets = [line.removeprefix("• ").replace("\u2060", "") for line in lines if line.startswith("•")]
    assert bullets == NEW_BULLETS[lang]
    assert "company_gone" not in "".join(
        messages.notice_lines("X", CUI, [Change("company_gone", ())], date(2026, 12, 30), lang)
    )
