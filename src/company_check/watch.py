"""Watches: the daily check of watched companies, and what counts as a change.

A watch keeps its own copy of the report its user knows, the baseline. What a source cannot say now contradicts
nothing: the baseline keeps the old data. Beside it the watch keeps a memory: every court case it has seen, and how
well each source is checked. Court cases are compared with the memory, never with the few that a report lists.
Only `WATCHED_SOURCES` are followed: what a report has from others is not compared, kept or told.
"""

import asyncio
import logging
from collections.abc import Awaitable, Iterable
from datetime import date, datetime, timedelta
from typing import Literal, NamedTuple

import asyncpg
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from pydantic import BaseModel, ConfigDict, ValidationError

from company_check import db, messages
from company_check.graph import Deps, Progress
from company_check.logs import kind_of
from company_check.models import WATCHED_SOURCES, Fact, Flag, Refusal, Report, SourceResult
from company_check.presentation import BUCHAREST
from company_check.report import build_report
from company_check.rules import evaluate, expected_balance_year
from company_check.sources.courts import LISTED_CASES, name_searched
from company_check.texts import Lang

# Every watch is checked once a day, from this hour in Romania.
_HOUR = 9
# How often the scheduler looks for watches that are due. It costs one query when none is.
_TICK_SECONDS = 15 * 60
# The longest flood wait sat out in the cycle.
_MAX_WAIT_SECONDS = 5 * 60
# How long a stopping bot waits for an alert that is on its way, to record it and not send it twice.
_SEND_ON_STOP_SECONDS = 10
# Flags that only repeat a change of a fact, which has its own message.
_FLAGS_OF_FACTS = frozenset({"inactive_anaf", "not_vat_payer"})
# Flags that rest on court cases. One that is no longer listed is not gone, so these are never reported as cleared.
_FLAGS_OF_CASES = frozenset({"insolvency_case", "similar_name_insolvency"})
# The days in a row a source, or the whole company, may be checked worse than its watcher knows.
_UNTOLD_DAYS = 7
# The most cases listed in one message.
_TOLD_CASES = 10
# From the best to the worst.
_STATES = ("full", "partial", "failed")
# What a baseline goes without: the details, which are not watched and can hold names, the older balance sheets, the
# risk level and the comparison with the industry,
DETAILS = {"risk": True, "comparison": True, "results": {"__all__": {"overview", "representatives", "older"}}}
# and, once the memory holds them in a smaller form, the keys.
_NOT_KEPT = {
    "risk": True,
    "comparison": True,
    "results": {"__all__": {"case_keys", "overview", "representatives", "older"}},
}

type State = Literal["full", "partial", "failed"]

logger = logging.getLogger(__name__)


class Change(NamedTuple):
    kind: str
    values: tuple


class _Stored(BaseModel):
    model_config = ConfigDict(frozen=True)


class Monitoring(_Stored):
    """How well a source, or the company as a whole, is checked, and what the watcher knows of that."""

    state: State = "full"
    told: State = "full"
    # Since which day it has been worse than what was told.
    worse_since: date | None = None


class Courts(_Stored):
    """The court cases seen under the company's current name, as numbers by court."""

    # The last full check, or the day the watch began if there was none: what was filed since then is new.
    since: date
    fully_checked: bool = False
    seen: dict[str, frozenset[str]] = {}
    # Those of them seen as an insolvency of the company itself.
    own: dict[str, frozenset[str]] = {}
    # The flags that rest on cases and were raised. A case that is no longer listed is not gone, so they stay.
    flags: frozenset[str] = frozenset()


class Memory(_Stored):
    """What a watch keeps beside its baseline."""

    courts: Courts
    sources: dict[str, Monitoring]
    company: Monitoring = Monitoring()


class Watched(NamedTuple):
    """A watch between two checks."""

    # None: the stored one cannot be read any more. The next report takes its place.
    baseline: Report | None
    memory: Memory
    gone: bool = False


# --- The difference ---


def _comparable(result: SourceResult) -> bool:
    return result.status != "failed" and not result.partial


def _number(fact: Fact) -> str:
    """What numbers the facts of one court case, registry status or balance sheet year."""
    return fact.id.rpartition(".")[2]


def _with_statuses(was: SourceResult, now: SourceResult) -> SourceResult:
    """The registry statuses known before, and those that a partial answer adds. It cannot say that one is gone."""
    if was.status == "failed":
        return now
    known = {fact.value for fact in was.facts if fact.key == "status_code"}
    added = [_number(fact) for fact in now.facts if fact.key == "status_code" and fact.value not in known]
    last = max((int(_number(fact)) for fact in was.facts), default=0)
    numbers = {number: last + place for place, number in enumerate(added, 1)}
    facts = [
        fact.model_copy(update={"id": f"{fact.id.rpartition('.')[0]}.{numbers[_number(fact)]}"})
        for fact in now.facts
        if _number(fact) in numbers
    ]
    return was.model_copy(update={"status": "ok", "facts": was.facts + facts}) if facts else was


def _kept(was: SourceResult, now: SourceResult) -> SourceResult:
    """What is known of a source from now on. Data that is not there any more contradicts nothing, so it is kept."""
    if now.source == "registry" and now.status == "ok" and now.partial:
        return _with_statuses(was, now)
    if not _comparable(now):
        return was
    if now.source == "courts":
        return now
    if now.source == "registry":
        return was if was.facts and not now.facts else now
    # ANAF leaves out blank values, and the years asked for move on each January.
    found = {fact.id for fact in now.facts}
    facts = now.facts + [fact for fact in was.facts if fact.id not in found]
    return now.model_copy(update={"facts": facts, "status": "ok" if facts else now.status})


def _renamed(old: Report, new: Report) -> bool:
    """Whether the courts are now searched under another name, so that their answers cannot be compared."""
    return name_searched(old.company.name) != name_searched(new.company.name)


def first_baseline(report: Report) -> str:
    """What a new watch stores of the report its user has seen: only what is watched, also of the flags.

    The summary can be about any source, and is not compared.
    """
    results = [result for result in report.results if result.source in WATCHED_SOURCES]
    flags = [flag for flag in report.flags if _sources_of(flag) <= set(WATCHED_SOURCES)]
    kept = {"results": results, "flags": flags, "sentences": []}
    return report.model_copy(update=kept).model_dump_json(exclude=DETAILS)


def merge(old: Report, new: Report) -> tuple[Report, Report]:
    """The two reports made comparable: what was known, and what is known now, which is the next baseline.

    What cannot be checked now keeps its old data. A source that is checked in full for the first time is taken
    over on both sides, because there is nothing to compare it with.
    The flags of both are judged on the same day, so that time passing is not a change at the company.
    """
    known = {result.source: result for result in old.results}
    found = {result.source: result for result in new.results}
    before, after = [], []
    for source in WATCHED_SOURCES:
        was, now = known[source], found[source]
        kept = _kept(was, now)
        after.append(kept)
        before.append(kept if _comparable(now) and not _comparable(was) else was)
    day = new.created_at.astimezone(BUCHAREST).date()
    return (
        old.model_copy(update={"results": before, "flags": evaluate(before, day)}),
        new.model_copy(update={"results": after, "flags": evaluate(after, day), "sentences": []}),
    )


def _values(report: Report, source: str, key: str) -> dict[str, object]:
    """The values of one kind of fact, by the number or year in their ids."""
    return {_number(fact): fact.value for fact in report.result(source).facts if fact.key == key}


def _sources_of(flag: Flag) -> set[str]:
    # Only a missing balance sheet may rest on no fact.
    return {fact_id.split(".")[0] for fact_id in flag.fact_ids} or {"anaf_financials"}


def _years(report: Report) -> dict[int, set[str]]:
    """The figures of each balance sheet year."""
    years: dict[int, set[str]] = {}
    for fact in report.result("anaf_financials").facts:
        if fact.as_of:
            years.setdefault(fact.as_of.year, set()).add(fact.key)
    return years


def _contradicted(flag: Flag, after: Report) -> bool:
    """Whether what is known now speaks against a flag that is no longer raised, rather than just lacking."""
    years = _years(after)
    newest = max(years, default=0)
    match flag.code:
        case "negative_equity":
            return "total_equity" in years.get(newest, ())
        case "net_loss":
            return "net_loss" in years.get(newest, ())
        case "revenue_drop":
            return all("net_revenue" in years.get(year, ()) for year in (newest, newest - 1))
        case "no_recent_balance_sheet":
            return newest >= expected_balance_year(after.created_at.astimezone(BUCHAREST).date())
    return True


def _listed_cases(report: Report) -> dict[tuple, dict[str, object]]:
    """The cases that the report lists by number and court, each with its other values by key."""
    listed: dict[str, dict[str, object]] = {}
    for fact in report.result("courts").facts:
        if fact.key.startswith("case_") and fact.key != "case_count":
            listed.setdefault(_number(fact), {})[fact.key] = fact.value
    return {(case["case_number"], case["case_court"]): case for case in listed.values()}


def _with(seen: dict[str, frozenset[str]], cases: Iterable[tuple[str, str]]) -> dict[str, frozenset[str]]:
    """The numbers by court with these cases, given as number and court, added."""
    added: dict[str, set[str]] = {}
    for number, court in cases:
        added.setdefault(court, set()).add(number)
    return seen | {court: seen.get(court, frozenset()) | numbers for court, numbers in added.items()}


def _searched_on(result: SourceResult) -> date | None:
    return next((fact.as_of for fact in result.facts if fact.key == "case_count"), None)


def _seen_from(courts: Courts, report: Report) -> Courts:
    """What is known of the cases once the watcher was told about this report."""
    result = report.result("courts")
    if result.status == "failed":
        return courts
    full = _comparable(result)
    if result.case_keys is None:
        # A baseline from an earlier version of the code. Beyond its list there may be cases it does not name.
        listed = _listed_cases(report)
        cases, own = list(listed), [key for key, case in listed.items() if case.get("case_insolvency") == "own"]
        full &= _values(report, "courts", "case_count")["case_count"] <= LISTED_CASES
    else:
        cases = [(key.number, key.court) for key in result.case_keys]
        own = [(key.number, key.court) for key in result.case_keys if key.own]
    return Courts(
        since=_searched_on(result) or courts.since if full else courts.since,
        fully_checked=courts.fully_checked or full,
        seen=_with(courts.seen, cases),
        own=_with(courts.own, own),
        flags=courts.flags | {flag.code for flag in report.flags if flag.code in _FLAGS_OF_CASES},
    )


def _case_changes(courts: Courts, new: Report) -> list[Change]:
    """The cases to tell about: every one not seen before, but for old ordinary ones until the first full check."""
    result, listed = new.result("courts"), _listed_cases(new)
    today = new.created_at.astimezone(BUCHAREST).date()
    changes, untold = [], 0
    # The company's own insolvency cases come first, then the newest.
    for number, court, own, filed in result.case_keys or ():
        recent = filed is not None and filed >= courts.since
        if number in courts.seen.get(court, ()):
            if not own or number in courts.own.get(court, ()):
                continue
            kind = "own_case"
        elif own or courts.fully_checked or recent or filed is None:
            # Without a date nothing shows that a case is old, nor that it is new. One in the future is mistyped.
            kind = "misdated_case" if filed and filed > today else "new_case" if recent else "found_case"
        else:
            untold += 1
            continue
        category = listed.get((number, court), {}).get("case_category")
        changes.append(Change(kind, (number, court, category, filed.isoformat() if filed else "")))
    if len(changes) > _TOLD_CASES:
        changes[_TOLD_CASES:] = [Change("more_cases", (len(changes) - _TOLD_CASES,))]
    if untold and _comparable(result):
        changes.append(Change("older_cases", (untold,)))
    return changes


def diff_reports(old: Report, new: Report, courts: Courts) -> list[Change]:
    """What changed at the company. Retrieval dates, wording and order are not changes.

    The court cases of `new` are compared with those in `courts`.
    """
    before, after = merge(old, new)
    renamed = _renamed(old, new)
    changes = []
    if before.company.name != after.company.name:
        changes.append(Change("name", (before.company.name, after.company.name)))
    for key, kind in (("vat_payer", "vat"), ("inactive", "inactive")):
        was = _values(before, "anaf_company", key).get(key)
        now = _values(after, "anaf_company", key).get(key)
        if was is not None and now is not None and was != now:
            changes.append(Change(kind, (now,)))

    # The flags on cases come from the new report itself, and are compared with those raised at any time.
    flags = [f for f in after.flags if f.code not in _FLAGS_OF_CASES]
    flags += [f for f in new.flags if f.code in _FLAGS_OF_CASES]
    of_cases = courts.flags
    if renamed:
        changes.append(Change("courts_renamed", ()))
        changes += [Change("flag_present", (f.code,)) for f in flags if f.code == "insolvency_case"]
        of_cases = _FLAGS_OF_CASES
    known = {flag.code for flag in before.flags} - _FLAGS_OF_CASES | of_cases
    # The sources that are checked in full for the first time, with what the user has not seen.
    seen = {flag.code for flag in old.flags} - _FLAGS_OF_CASES | of_cases | _FLAGS_OF_FACTS
    for source in WATCHED_SOURCES:
        if not _comparable(old.result(source)) and _comparable(new.result(source)):
            unseen = [f.code for f in flags if source in _sources_of(f) and f.code not in seen]
            changes.append(Change("first_check", (source,)))
            changes += [Change("flag_present", (code,)) for code in unseen]
            seen |= set(unseen)
            known |= set(unseen)

    raised = {flag.code for flag in flags}
    changes += [Change("flag_raised", (f.code,)) for f in flags if f.code not in known | _FLAGS_OF_FACTS]
    changes += [
        Change("flag_cleared", (f.code,))
        for f in before.flags
        if f.code not in raised | _FLAGS_OF_FACTS | _FLAGS_OF_CASES and _contradicted(f, after)
    ]

    statuses = []
    for report in (before, after):
        names = _values(report, "registry", "status")
        statuses.append({code: names.get(n) for n, code in _values(report, "registry", "status_code").items()})
    was, now = statuses
    # The first statuses there are to see are not new at the company.
    if before.result("registry").status != "failed":
        changes += [Change("status_added", (name,)) for code, name in now.items() if code not in was]
    changes += [Change("status_removed", (name,)) for code, name in was.items() if code not in now]
    if not renamed:
        changes += _case_changes(courts, new)

    years = _years(before)
    newest = max(years, default=0)
    changes += [Change("balance_year", (year,)) for year in sorted(_years(after).keys() - years) if year > newest]
    return changes


# --- What a day's check means for a watch ---


def _state(result: SourceResult) -> State:
    if result.status == "failed":
        return "failed"
    return "partial" if result.partial else "full"


def _states(report: Report) -> dict[str, State]:
    return {result.source: _state(result) for result in report.results if result.source in WATCHED_SOURCES}


def _monitored(was: Monitoring, state: State, day: date) -> tuple[Monitoring, bool]:
    """One more day, on which something was found in this state, and whether the watcher is now to be told so."""
    if state == "full":
        return Monitoring(), was.told != "full"
    if _STATES.index(state) <= _STATES.index(was.told):
        return Monitoring(state=state, told=was.told), False
    since = was.worse_since or day
    if (day - since).days < _UNTOLD_DAYS - 1:
        return Monitoring(state=state, told=was.told, worse_since=since), False
    return Monitoring(state=state, told=state), True


def _monitored_sources(
    was: dict[str, Monitoring], states: dict[str, State], day: date
) -> tuple[dict[str, Monitoring], list[Change]]:
    sources, changes = {}, []
    for source, state in states.items():
        sources[source], due = _monitored(was.get(source, Monitoring()), state, day)
        if due:
            kind = {"full": "fully_monitored", "partial": "partly_monitored", "failed": "not_monitored"}[state]
            changes.append(Change(kind, (source,)))
    return sources, changes


def begin(baseline: Report, day: date) -> Memory:
    """The memory of a watch that began on `day` with this report, whose gaps were named to the watcher."""
    # A baseline from an earlier version of the code may have been taken after that day.
    since = _searched_on(baseline.result("courts")) or day
    return Memory(
        courts=_seen_from(Courts(since=since), baseline),
        sources={source: Monitoring(state=state, told=state) for source, state in _states(baseline).items()},
    )


def follow(watched: Watched, outcome: Report | Refusal | None, day: date) -> tuple[list[Change], Watched]:
    """What to tell a watcher after a check made on `day`, and the watch once it is told.

    No outcome is a check that raised.
    """
    baseline, memory, gone = watched
    answered = isinstance(outcome, Report) or (isinstance(outcome, Refusal) and outcome.reason == "not_found")
    company, due = _monitored(memory.company, "full" if answered else "failed", day)
    if not answered:
        # The sources stay as they were last seen, and their days go on.
        states = {source: monitoring.state for source, monitoring in memory.sources.items()}
        sources, changes = _monitored_sources(memory.sources, states, day)
        if due:
            changes.append(Change("unchecked", ((memory.company.worse_since or day).isoformat(),)))
        return changes, Watched(baseline, memory.model_copy(update={"company": company, "sources": sources}), gone)

    changes = [Change("checked_again", ())] if due else []
    if not isinstance(outcome, Report):
        if due or not gone:
            changes.append(Change("company_gone", ()))
        return changes, Watched(baseline, memory.model_copy(update={"company": company}), True)

    if gone:
        changes.append(Change("found_again", ()))
    courts = memory.courts
    sources, monitored = _monitored_sources(memory.sources, _states(outcome), day)
    if baseline is not None:
        changes += diff_reports(baseline, outcome, courts)
        # A first full check has its own message.
        first = [Change("fully_monitored", change.values) for change in changes if change.kind == "first_check"]
        monitored = [change for change in monitored if change not in first]
    if baseline is None or _renamed(baseline, outcome):
        courts = Courts(since=day)
    after = Memory(courts=_seen_from(courts, outcome), sources=sources, company=company)
    # Without a baseline the report is compared with itself, which leaves only what is watched.
    return changes + monitored, Watched(merge(baseline or outcome, outcome)[1], after)


# --- The daily check ---


def _last_slot(now: datetime) -> datetime:
    local = now.astimezone(BUCHAREST)
    slot = local.replace(hour=_HOUR, minute=0, second=0, microsecond=0)
    return slot if slot <= local else slot - timedelta(days=1)


def _parse[T: BaseModel](model: type[T], stored: str | None) -> T | None:
    try:
        return model.model_validate_json(stored) if stored else None
    except ValidationError:
        # Saved by an earlier version of the code.
        logger.warning("a watch's stored %s no longer parses", model.__name__)
        return None


def _stored_watch(watch: asyncpg.Record, day: date) -> Watched:
    baseline, memory = _parse(Report, watch["baseline"]), _parse(Memory, watch["memory"])
    if memory is None and baseline is not None:
        # The first check of the watch, or one from before the memory. The report may be older than the watch.
        began = min(moment.astimezone(BUCHAREST).date() for moment in (watch["created_at"], baseline.created_at))
        memory = begin(baseline, began)
    return Watched(baseline, memory or Memory(courts=Courts(since=day), sources={}), watch["gone"])


async def _tell(
    bot: Bot, deps: Deps, watch: asyncpg.Record, cui: int, lang: Lang, outcome: Report | Refusal | None
) -> None:
    """Send one watcher what changed, then record the check. Without delivery, the watch stays as it was.

    A watch that waits for the daily limit is not checked: it stays due.
    """
    user_id = watch["user_id"]
    baseline, gone, memory = None, None, None
    try:
        day = deps.now().astimezone(BUCHAREST).date()
        watched = _stored_watch(watch, day)
        changes, after = follow(watched, outcome, day)
        if changes:
            if isinstance(outcome, Report):
                known = outcome
                lines = messages.change_lines(outcome, changes, lang)
            else:
                known = watched.baseline
                lines = messages.notice_lines(known.company.name if known else str(cui), cui, changes, day, lang)
            stamp = messages.stamp(known) if known else 0
            keyboard = messages.alert_keyboard(cui, lang, watched=True, stamp=stamp)
            await messages.send(bot, user_id, lines, keyboard, _MAX_WAIT_SECONDS)
        baseline = after.baseline.model_dump_json(exclude=_NOT_KEPT) if after.baseline else None
        gone, memory = after.gone, after.memory.model_dump_json()
    except TelegramForbiddenError:
        logger.info("a user blocked the bot or is deleted: their watches are removed")
        await db.delete_watches(deps.pool, user_id)
        return
    except Exception as error:
        logger.warning("a watch of %d could not be told: %s", cui, kind_of(error))
    waits = isinstance(outcome, Refusal) and outcome.reason == "daily_limit"
    checked_at = None if waits else deps.now()
    await db.mark_checked(deps.pool, user_id, cui, watch["created_at"], checked_at, baseline, gone, memory)


async def _finishing(work: Awaitable[None]) -> None:
    """Let a message that is being sent be recorded even if the bot is stopping."""
    task = asyncio.ensure_future(work)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait([task], timeout=_SEND_ON_STOP_SECONDS)
        task.cancel()
        raise


async def _no_progress(event: Progress) -> None:
    pass


async def run_watch_cycle(bot: Bot, deps: Deps) -> None:
    """Check every watch that is due, one company after another, and tell the watchers what changed."""
    slot = _last_slot(deps.now())
    users = list(deps.settings.allowed_user_ids)
    limit_reached = False
    for due in await db.fetch_due(deps.pool, slot, users):
        cui, lang = due["cui"], due["lang"]
        if not limit_reached:
            try:
                outcome = await build_report(cui, lang, deps, _no_progress, force=True)
            except Exception as error:
                logger.error("the watch check of %d failed: %s", cui, kind_of(error))
                outcome = None
            if isinstance(outcome, Refusal) and outcome.reason == "daily_limit":
                logger.warning("the daily limit is reached: the other watches wait")
                # Nothing more is checked, but those who wait too long are still told.
                limit_reached = True
        # Read now, not before the check, which takes a while: a watch may have been removed.
        for watch in await db.fetch_due_watchers(deps.pool, cui, lang, slot, users):
            try:
                await _finishing(_tell(bot, deps, watch, cui, lang, outcome))
            except Exception as error:
                # The others are still told. This one stays due.
                logger.error("a watch of %d could not be recorded: %s", cui, kind_of(error))


async def watch_forever(bot: Bot, deps: Deps) -> None:
    """Run the cycle now, which catches up after downtime, and then again and again."""
    while True:
        try:
            await run_watch_cycle(bot, deps)
        except Exception as error:
            logger.error("the watch cycle failed: %s", kind_of(error))
        await asyncio.sleep(_TICK_SECONDS)
