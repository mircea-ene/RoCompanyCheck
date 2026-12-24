"""Random histories of a watched company, checked against what must hold on every day whatever happens."""

import random
from datetime import timedelta

import pytest
from facts import courts, financials, registry
from fakes import NOW
from test_watch import failed
from test_watch_sequences import UNAVAILABLE, on_day

from company_check.models import Report
from company_check.watch import Memory, Watched, begin, follow

DAYS = 90
STATES = ("full", "partial", "failed")
FIRST_DAY = NOW.date()
CHECKED_SOURCES = ("courts", "anaf_financials", "registry")
# What each message about how something is checked lets the user believe.
BELIEFS = {
    "first_check": "full",
    "fully_monitored": "full",
    "partly_monitored": "partial",
    "not_monitored": "failed",
    "checked_again": "full",
    "unchecked": "failed",
}


def runs(rng: random.Random, states: tuple, weights: tuple) -> list[str]:
    """A state for each day, in stretches of one state that are often long."""
    days = []
    while len(days) <= DAYS:
        days += rng.choices(states, weights) * rng.choice((1, 1, 2, 3, 6, 7, 8, 15, 30))
    return days


class History:
    """What really happens at a company, and what the sources answer about it on each day."""

    def __init__(self, seed: int) -> None:
        self.rng = rng = random.Random(seed)
        self.cases = [self._case(n, own, before=True) for n, own in enumerate(self._owned(0, 3, 30))]
        self.cases += [self._case(1000 + n, False, before=True) for n in range(rng.choice((0, 5, 40)))]
        self.cases += [self._case(2000 + n, rng.random() < 0.2, before=False) for n in range(rng.choice((3, 20, 60)))]
        self.states = {source: runs(rng, STATES, (3, 3, 2)) for source in CHECKED_SOURCES}
        self.reachable = runs(rng, (True, False), (4, 1))
        # The user watches from a report, so the company could be checked then.
        self.reachable[0] = True

    def _owned(self, *counts: int) -> list[bool]:
        return [True] * self.rng.choice(counts)

    def _case(self, number: int, own: bool, before: bool) -> dict:
        filed = self.rng.randint(-900, 0) if before else self.rng.randint(-5, DAYS)
        # Most cases are published at once, some weeks later.
        published = filed + self.rng.choice((0, 0, 1, 5, 40))
        return {"n": number, "own": own, "filed": filed, "published": published}

    def answer(self, day: int):
        """What the courts answer: every published case, some months of them, or nothing."""
        state = self.states["courts"][day]
        if state == "failed":
            return failed("courts"), set()
        shown = [case for case in self.cases if case["published"] <= day]
        if state == "partial":
            months = {month for month in range(-31, 4) if self.rng.random() < 0.5}
            shown = [case for case in shown if case["filed"] // 30 in months]
        self.rng.shuffle(shown)
        shown.sort(key=lambda case: (case["own"], case["filed"]), reverse=True)
        listed = [
            {
                "number": str(case["n"]),
                "court": f"Tribunalul{case['n'] % 3}",
                "date": (FIRST_DAY + timedelta(days=case["filed"])).isoformat(),
                "insolvency": "own" if case["own"] else "",
            }
            for case in shown
        ]
        return courts(*listed, partial=state == "partial"), {case["n"] for case in shown}

    def report(self, day: int) -> tuple[Report, set[int]]:
        cases, shown = self.answer(day)
        results = {"courts": cases}
        for source, healthy in (("anaf_financials", financials({})), ("registry", registry((1048, "funcțiune")))):
            state = self.states[source][day]
            result = failed(source) if state == "failed" else healthy
            results[source] = result.model_copy(update={"partial": state == "partial"})
        return on_day(day, **results), shown


def follow_history(seed: int) -> list[dict]:
    """Run the watch over the history: for each day what was there to see, and what was told."""
    history = History(seed)
    first, shown = history.report(0)
    watched = Watched(first, begin(first, FIRST_DAY))
    days = [{"day": 0, "report": True, "shown": shown, "changes": []}]
    for day in range(1, DAYS + 1):
        outcome, shown = history.report(day) if history.reachable[day] else (UNAVAILABLE, set())
        changes, after = follow(watched, outcome, FIRST_DAY + timedelta(days=day))
        watched = after._replace(memory=Memory.model_validate_json(after.memory.model_dump_json()))
        days.append({"day": day, "report": history.reachable[day], "shown": shown, "changes": changes})
    for told in days:
        told["states"] = {source: history.states[source][told["day"]] for source in CHECKED_SOURCES}
        told["by_kind"] = {}
        for change in told["changes"]:
            told["by_kind"].setdefault(change.kind, []).append(change.values)
    days[0]["cases"] = {case["n"]: case for case in history.cases}
    return days


SEEDS = range(150)
_FLAG = ("insolvency_case",)


@pytest.fixture(scope="module")
def histories():
    return [follow_history(seed) for seed in SEEDS]


def told_cases(day: dict, *kinds: str) -> list[int]:
    return [int(values[0]) for kind in kinds for values in day["by_kind"].get(kind, [])]


def number_told(day: dict) -> int:
    """How many cases a message tells of, listed or only counted as more."""
    return len(told_cases(day, "new_case", "found_case")) + sum(n for (n,) in day["by_kind"].get("more_cases", []))


def test_the_histories_hold_what_is_to_be_tested(histories):
    kinds = {kind for days in histories for day in days for kind in day["by_kind"]}
    assert set(BELIEFS) | {"new_case", "found_case", "more_cases", "older_cases"} <= kinds
    assert any(sum(days[0]["cases"][n]["own"] for n in days[0]["shown"]) > 20 for days in histories)


def test_no_case_is_told_twice(histories):
    for days in histories:
        told = [n for day in days for n in told_cases(day, "new_case", "found_case")]
        assert len(told) == len(set(told))


def test_no_case_is_told_that_was_in_an_earlier_answer(histories):
    for days in histories:
        seen = set()
        for day in days:
            assert not seen & set(told_cases(day, "new_case", "found_case"))
            seen |= day["shown"]


def test_a_new_case_was_filed_since_the_last_full_check_and_a_found_one_before(histories):
    for days in histories:
        since = 0
        for day in days:
            filed = {n: days[0]["cases"][n]["filed"] for n in day["shown"]}
            assert all(filed[n] >= since for n in told_cases(day, "new_case"))
            assert all(filed[n] < since for n in told_cases(day, "found_case"))
            if day["report"] and day["states"]["courts"] == "full":
                since = day["day"]


def test_every_own_insolvency_case_is_told_on_the_day_it_is_first_seen(histories):
    for days in histories:
        cases, seen = days[0]["cases"], set(days[0]["shown"])
        for day in days[1:]:
            unseen = {n for n in day["shown"] - seen if cases[n]["own"]}
            listed = {n for n in told_cases(day, "new_case", "found_case") if cases[n]["own"]}
            # Those that do not fit into the message are counted there, and never behind an ordinary case.
            assert listed <= unseen and len(listed) == min(len(unseen), 10)
            assert number_told(day) >= len(unseen)
            seen |= day["shown"]


def test_every_ordinary_case_is_told_or_counted_from_the_first_full_check_on(histories):
    for days in histories:
        cases, seen = days[0]["cases"], set(days[0]["shown"])
        checked = days[0]["states"]["courts"] == "full"
        for day in days[1:]:
            full = day["report"] and day["states"]["courts"] == "full"
            unseen = day["shown"] - seen
            older = {n for n in unseen if not checked and not cases[n]["own"] and cases[n]["filed"] < 0}
            assert number_told(day) == len(unseen - older)
            assert day["by_kind"].get("older_cases", []) == ([(len(older),)] if older and full else [])
            seen |= day["shown"]
            checked |= full


def test_a_message_lists_at_most_ten_cases(histories):
    assert all(len(told_cases(day, "new_case", "found_case")) <= 10 for days in histories for day in days)


def test_a_court_flag_is_told_once_and_never_as_cleared(histories):
    for days in histories:
        cases = days[0]["cases"]
        owned = [day["day"] for day in days if any(cases[n]["own"] for n in day["shown"])]
        kinds = ("flag_raised", "flag_present")
        raised = [
            day["day"] for day in days for kind in kinds for _ in range(day["by_kind"].get(kind, []).count(_FLAG))
        ]
        assert raised == [day for day in owned[:1] if day > 0]
        assert not any("flag_cleared" in day["by_kind"] for day in days)


def test_no_one_goes_a_week_without_hearing_that_something_is_checked_worse(histories):
    for days in histories:
        for watched in (*CHECKED_SOURCES, "company"):
            state = believed = "full" if watched == "company" else days[0]["states"][watched]
            worse = 0
            for day in days[1:]:
                if watched == "company":
                    state = "full" if day["report"] else "failed"
                elif day["report"]:
                    state = day["states"][watched]
                before = believed
                for change in day["changes"]:
                    about = change.values[0] if change.kind.endswith(("monitored", "first_check")) else "company"
                    if change.kind in BELIEFS and about == watched:
                        # Each message says something else than the last, and what is so now.
                        assert believed != BELIEFS[change.kind] == state
                        believed = BELIEFS[change.kind]
                is_worse = STATES.index(state) > STATES.index(before)
                worse = worse + 1 if is_worse else 0
                # Told on the seventh day, not before. That things are fine again is said at once.
                assert (believed != before) == (worse == 7 or (state == "full" != before))
                worse *= worse < 7
