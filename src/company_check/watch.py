"""Watches: the daily check of watched companies, and what counts as a change.

A watch keeps its own copy of the report its user knows, the baseline. What a source cannot say now contradicts
nothing: the baseline keeps the old data. A court case that is no longer listed is such absent data, and is
remembered, so that it is not told again when it returns.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import NamedTuple

import asyncpg
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from pydantic import ValidationError

from company_check import db, messages
from company_check.graph import SOURCES, Deps, Progress
from company_check.models import Fact, Flag, Refusal, Report, SourceResult
from company_check.presentation import BUCHAREST
from company_check.report import build_report
from company_check.rules import evaluate, expected_balance_year
from company_check.sources.courts import name_searched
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
# Marks the number of a case that the baseline remembers and the last answer did not list.
_REMEMBERED = "kept"
# The days in a row a source, or the whole company, may go unchecked before the watcher is told.
_UNMONITORED_DAYS = 7
# The key in `gaps` for a company that could not be checked at all. The other keys are sources.
_COMPANY = "company"

logger = logging.getLogger(__name__)


class Change(NamedTuple):
    kind: str
    values: tuple


class News(NamedTuple):
    """What one day's check means for one watch."""

    changes: list[Change]
    # None: the baseline stays.
    baseline: Report | None
    gone: bool
    # What is not checked in full, a source or the company: since which day, and whether the watcher was told.
    gaps: dict[str, dict]


# --- The difference ---


def _comparable(result: SourceResult) -> bool:
    return result.status != "failed" and not result.partial


def _number(fact: Fact) -> str:
    """What numbers the facts of one court case, registry status or balance sheet year."""
    return fact.id.rpartition(".")[2]


def _is_case_fact(fact: Fact) -> bool:
    return fact.key.startswith("case_") and fact.key != "case_count"


def _cases(result: SourceResult) -> dict[tuple, dict[str, Fact]]:
    """The listed court cases by number and court, each as its facts by key."""
    listed: dict[str, dict[str, Fact]] = {}
    for fact in result.facts:
        if _is_case_fact(fact):
            listed.setdefault(_number(fact), {})[fact.key] = fact
    return {(case["case_number"].value, case["case_court"].value): case for case in listed.values()}


def _is_own(case: dict[str, Fact]) -> bool:
    fact = case.get("case_insolvency")
    return fact is not None and fact.value == "own"


def _is_listed(case: dict[str, Fact]) -> bool:
    """Whether the answer that was kept last listed the case."""
    return not _number(case["case_number"]).startswith(_REMEMBERED)


def _with_cases(result: SourceResult, cases: dict[tuple, dict[str, Fact]], counts: dict[str, int]) -> SourceResult:
    """The court result with these cases in place of its own, and these counts."""
    facts = [
        fact.model_copy(update={"value": counts[fact.key]}) if fact.key in counts else fact
        for fact in result.facts
        if not _is_case_fact(fact)
    ]
    for position, case in enumerate(cases.values(), 1):
        number = f"{position}" if _is_listed(case) else f"{_REMEMBERED}{position}"
        facts += [fact.model_copy(update={"id": f"courts.{fact.key}.{number}"}) for fact in case.values()]
    return result.model_copy(update={"facts": facts})


def _counts(result: SourceResult) -> dict[str, int]:
    return {fact.key: fact.value for fact in result.facts if not _is_case_fact(fact) and isinstance(fact.value, int)}


def _filed(case: dict[str, Fact]) -> str:
    return str(case["case_date"].value) if "case_date" in case else ""


def _searched(result: SourceResult) -> str:
    """The day of the last complete check. A case fact may carry the day of a later, partial one."""
    return max((f.as_of.isoformat() for f in result.facts if f.as_of and not _is_case_fact(f)), default="")


def _news_test(was: SourceResult) -> Callable[[dict[str, Fact]], bool]:
    """Whether a case that `was` does not know is one to tell the watcher about."""
    if _comparable(was):
        # Every case was known then, but for those beyond the end of a list cut short, which are older.
        oldest = _oldest_of_cut_list(was)
        return lambda case: _is_own(case) or not oldest or _filed(case) > oldest
    # Without a complete check, only the date shows that a case was not there before.
    searched = _searched(was)
    return lambda case: _is_own(case) or (bool(searched) and _filed(case) >= searched)


def _still_own(was: dict[str, Fact], now: dict[str, Fact]) -> dict[str, Fact]:
    """A case once listed as the company's own insolvency stays so, or its flag would come and go."""
    return now | {"case_insolvency": was["case_insolvency"]} if _is_own(was) else now


def _with_partial_cases(was: SourceResult, now: SourceResult) -> SourceResult:
    """What was known about the cases, with what a partial search found added. Nothing is taken away.

    The counts keep the date of `was`: the months that could not be searched may hold cases filed since.
    """
    news = _news_test(was)
    cases = _cases(was)
    listed = sum(map(_is_listed, cases.values()))
    for key, case in _cases(now).items():
        if key in cases:
            if not _is_listed(cases[key]) or _is_own(case):
                cases[key] = _still_own(cases[key], case)
        # A case that is not told stays unknown, for the next complete check to judge.
        elif news(case):
            cases[key] = case
    before, found = _counts(was), _counts(now)
    unclear = "unclear_insolvency_count"
    counts = {
        # Only what was added counts: a list cut short must stay recognisable as one.
        "case_count": before.get("case_count", 0) + sum(map(_is_listed, cases.values())) - listed,
        "own_insolvency_count": max(before.get("own_insolvency_count", 0), sum(map(_is_own, cases.values()))),
        unclear: max(before.get(unclear, 0), found.get(unclear, 0)),
    }
    return _with_cases(was, cases, counts)


def _with_known_cases(was: SourceResult, now: SourceResult) -> SourceResult:
    """A complete answer, which also remembers the cases that were known and that it does not list."""
    cases = _cases(now)
    # Where the period that was searched starts. An older case cannot be listed again, unless it is an own
    # insolvency case.
    since = next((str(fact.value) for fact in now.facts if fact.key == "searched_from"), "")
    for key, case in _cases(was).items():
        if key in cases:
            cases[key] = _still_own(case, cases[key])
        elif _is_own(case) or not _filed(case) or _filed(case) >= since:
            cases[key] = {
                name: fact.model_copy(update={"id": f"courts.{name}.{_REMEMBERED}"}) for name, fact in case.items()
            }
    before, found = _counts(was), _counts(now)
    unclear = "unclear_insolvency_count"
    counts = {
        "own_insolvency_count": max(found.get("own_insolvency_count", 0), sum(map(_is_own, cases.values()))),
        unclear: max(before.get(unclear, 0), found.get(unclear, 0)),
    }
    return _with_cases(now, cases, counts)


def _kept(was: SourceResult, now: SourceResult) -> SourceResult:
    """What is known of a source from now on. Data that is not there any more contradicts nothing, so it is kept."""
    if now.status == "failed":
        return was
    if was.status == "failed":
        # Of a partial result only the courts are worth keeping: an own insolvency case must not wait.
        return now if _comparable(now) or now.source == "courts" else was
    if now.partial:
        return _with_partial_cases(was, now) if now.source == "courts" else was
    if now.source == "courts":
        return _with_known_cases(was, now)
    if now.source == "registry":
        return was if was.facts and not now.facts else now
    # ANAF leaves out blank values, and the years asked for move on each January.
    found = {fact.id for fact in now.facts}
    facts = now.facts + [fact for fact in was.facts if fact.id not in found]
    return now.model_copy(update={"facts": facts, "status": "ok" if facts else now.status})


def _renamed(old: Report, new: Report) -> bool:
    """Whether the courts are now searched under another name, so that their answers cannot be compared."""
    return name_searched(old.company.name) != name_searched(new.company.name)


def merge(old: Report, new: Report) -> tuple[Report, Report]:
    """The two reports made comparable: what was known, and what is known now, which is the next baseline.

    What cannot be checked now keeps its old data. A source that is checked in full for the first time is taken
    over on both sides, because there is nothing to compare it with, and so are the courts after a change of name.
    The flags of both are judged on the same day, so that time passing is not a change at the company.
    """
    known = {result.source: result for result in old.results}
    found = {result.source: result for result in new.results}
    before, after = [], []
    for source in SOURCES:
        was, now = known[source], found[source]
        if source == "courts" and _renamed(old, new):
            was = now
        kept = _kept(was, now)
        after.append(kept)
        before.append(kept if _comparable(now) and not _comparable(was) else was)
    day = new.created_at.astimezone(BUCHAREST).date()
    return (
        old.model_copy(update={"results": before, "flags": evaluate(before, day)}),
        new.model_copy(update={"results": after, "flags": evaluate(after, day)}),
    )


def _result(report: Report, source: str) -> SourceResult:
    return next(result for result in report.results if result.source == source)


def _values(report: Report, source: str, key: str) -> dict[str, object]:
    """The values of one kind of fact, by the number or year in their ids."""
    return {_number(fact): fact.value for fact in _result(report, source).facts if fact.key == key}


def _sources_of(flag: Flag) -> set[str]:
    # Only a missing balance sheet may rest on no fact.
    return {fact_id.split(".")[0] for fact_id in flag.fact_ids} or {"anaf_financials"}


def _years(report: Report) -> dict[int, set[str]]:
    """The figures of each balance sheet year."""
    years: dict[int, set[str]] = {}
    for fact in _result(report, "anaf_financials").facts:
        if fact.as_of:
            years.setdefault(fact.as_of.year, set()).add(fact.key)
    return years


def _contradicted(flag: Flag, after: Report) -> bool:
    """Whether what is known now speaks against a flag that is no longer raised, rather than just lacking."""
    if flag.code in _FLAGS_OF_CASES:
        return False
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


def _oldest_of_cut_list(result: SourceResult) -> str:
    """The date before which a case that was not listed may just have been beyond the end of the list."""
    cases = [case for case in _cases(result).values() if _is_listed(case)]
    total = next((fact.value for fact in result.facts if fact.key == "case_count"), 0)
    # A list cut short shows the own insolvency cases and then the newest.
    dated = [str(case["case_date"].value) for case in cases if not _is_own(case) and "case_date" in case]
    return min(dated, default="") if total > len(cases) else ""


def _case_changes(was: SourceResult, now: SourceResult, after: SourceResult) -> list[Change]:
    """The cases to tell about, given what was known, what was just found and what is known now."""
    # Taken over silently: there was nothing before.
    if now.status == "failed" or (was.status == "failed" and _comparable(now)):
        return []
    known = _cases(was)
    news = _news_test(was)
    searched = _searched(was)
    changes = []
    for (number, court), case in _cases(after).items():
        if (number, court) in known or not news(case):
            continue
        filed = _filed(case)
        category = case["case_category"].value if "case_category" in case else None
        older = bool(searched) and filed < searched
        kind = "found_case" if _is_own(case) and (older or was.status == "failed") else "new_case"
        changes.append(Change(kind, (number, court, category, filed)))
    return changes


def diff_reports(old: Report, new: Report) -> list[Change]:
    """What changed at the company. Retrieval dates, wording and order are not changes."""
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

    # What the user has not seen, from the sources that are checked in full for the first time.
    seen = {flag.code for flag in old.flags} | _FLAGS_OF_FACTS
    for source in SOURCES:
        if source == "courts" and renamed:
            continue
        if not _comparable(_result(old, source)) and _comparable(_result(new, source)):
            unseen = [f.code for f in after.flags if source in _sources_of(f) and f.code not in seen]
            if unseen:
                changes.append(Change("first_check", (source,)))
                changes += [Change("flag_present", (code,)) for code in unseen]
                seen |= set(unseen)
    if renamed:
        changes.append(Change("courts_renamed", ()))
        changes += [Change("flag_present", (f.code,)) for f in after.flags if f.code == "insolvency_case"]

    raised = {flag.code for flag in after.flags}
    known = {flag.code for flag in before.flags}
    changes += [Change("flag_raised", (f.code,)) for f in after.flags if f.code not in known | _FLAGS_OF_FACTS]
    changes += [
        Change("flag_cleared", (f.code,))
        for f in before.flags
        if f.code not in raised | _FLAGS_OF_FACTS and _contradicted(f, after)
    ]

    statuses = []
    for report in (before, after):
        names = _values(report, "registry", "status")
        statuses.append({code: names.get(n) for n, code in _values(report, "registry", "status_code").items()})
    was, now = statuses
    changes += [Change("status_added", (name,)) for code, name in now.items() if code not in was]
    changes += [Change("status_removed", (name,)) for code, name in was.items() if code not in now]
    if not renamed:
        changes += _case_changes(_result(old, "courts"), _result(new, "courts"), _result(after, "courts"))

    years = _years(before)
    newest = max(years, default=0)
    changes += [Change("balance_year", (year,)) for year in sorted(_years(after).keys() - years) if year > newest]
    return changes


# --- What a day's check means for a watch ---


def _followed(gap: dict | None, day: date) -> tuple[dict, bool]:
    """One more day on which something was not checked: the gap, and whether it is now to be told."""
    gap = gap or {"since": day.isoformat(), "told": False}
    if gap["told"] or (day - date.fromisoformat(gap["since"])).days < _UNMONITORED_DAYS - 1:
        return gap, False
    return gap | {"told": True}, True


def _gaps(old: Report, new: Report, gaps: dict[str, dict]) -> tuple[dict[str, dict], list[Change]]:
    """Follow the sources that were checked in full before and are not now, and say which have been so too long."""
    day = new.created_at.astimezone(BUCHAREST).date()
    following, changes = {}, []
    for source in SOURCES:
        now = _result(new, source)
        if _comparable(now) or not (source in gaps or _comparable(_result(old, source))):
            continue
        following[source], due = _followed(gaps.get(source), day)
        if due:
            kind = "not_monitored" if now.status == "failed" else "partly_monitored"
            changes.append(Change(kind, (source,)))
    return following, changes


def follow(
    baseline: Report | None, outcome: Report | Refusal | None, gone: bool, gaps: dict[str, dict], day: date
) -> News:
    """What to tell a watcher after a check made on `day`, and what to keep once it is told.

    No outcome is a check that raised.
    """
    if isinstance(outcome, Refusal) and outcome.reason == "not_found":
        answered = {key: gap for key, gap in gaps.items() if key != _COMPANY}
        return News([] if gone else [Change("company_gone", ())], None, True, answered)
    if not isinstance(outcome, Report):
        gap, due = _followed(gaps.get(_COMPANY), day)
        changes = [Change("unchecked", (gap["since"],))] if due else []
        return News(changes, None, gone, gaps | {_COMPANY: gap})
    changes = [Change("found_again", ())] if gone else []
    if baseline is None:
        return News(changes, outcome, False, {})
    gaps, unmonitored = _gaps(baseline, outcome, gaps)
    changes += diff_reports(baseline, outcome) + unmonitored
    return News(changes, merge(baseline, outcome)[1], False, gaps)


# --- The daily check ---


def _last_slot(now: datetime) -> datetime:
    local = now.astimezone(BUCHAREST)
    slot = local.replace(hour=_HOUR, minute=0, second=0, microsecond=0)
    return slot if slot <= local else slot - timedelta(days=1)


def _parse(baseline: str) -> Report | None:
    try:
        return Report.model_validate_json(baseline)
    except ValidationError:
        # Saved by an earlier version of the code.
        logger.warning("a watch's baseline no longer parses")
        return None


async def _tell(
    bot: Bot, deps: Deps, watch: asyncpg.Record, cui: int, lang: Lang, outcome: Report | Refusal | None
) -> None:
    """Send one watcher what changed, then record the check. Without delivery, the baseline stays as it was.

    A watch that waits for the daily limit is not checked: it stays due.
    """
    user_id = watch["user_id"]
    baseline, gone, gaps = None, None, None
    try:
        old = _parse(watch["baseline"])
        day = deps.now().astimezone(BUCHAREST).date()
        news = follow(old, outcome, watch["gone"], json.loads(watch["gaps"] or "{}"), day)
        if news.changes:
            if isinstance(outcome, Report):
                stamp = messages.stamp(outcome)
                lines = messages.change_lines(outcome, news.changes, lang)
            else:
                stamp = messages.stamp(old) if old else 0
                name = old.company.name if old else str(cui)
                (change,) = news.changes
                if change.kind == "company_gone":
                    lines = messages.gone_lines(name, cui, lang)
                else:
                    lines = messages.unchecked_lines(name, cui, change.values[0], lang)
            keyboard = messages.report_keyboard(cui, lang, watched=True, stamp=stamp)
            await messages.send(bot, user_id, lines, keyboard, _MAX_WAIT_SECONDS)
        baseline = news.baseline.model_dump_json() if news.baseline else None
        gone, gaps = news.gone, json.dumps(news.gaps)
    except TelegramForbiddenError:
        logger.info("a user blocked the bot or is deleted: their watches are removed")
        await db.delete_watches(deps.pool, user_id)
        return
    except Exception as error:
        logger.warning("a watch of %d could not be told: %s", cui, type(error).__name__)
        baseline, gone, gaps = None, None, None
    waits = isinstance(outcome, Refusal) and outcome.reason == "daily_limit"
    checked_at = None if waits else deps.now()
    await db.mark_checked(deps.pool, user_id, cui, watch["created_at"], checked_at, baseline, gone, gaps)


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
                logger.error("the watch check of %d failed: %s", cui, type(error).__name__)
                outcome = None
            if isinstance(outcome, Refusal) and outcome.reason == "daily_limit":
                logger.warning("the daily limit is reached: the other watches wait")
                # Nothing more is checked, but those who wait too long are still told.
                limit_reached = True
        # Read now, not before the check, which takes a while: a watch may have been removed.
        for watch in await db.fetch_due_watchers(deps.pool, cui, lang, slot, users):
            await _finishing(_tell(bot, deps, watch, cui, lang, outcome))


async def watch_forever(bot: Bot, deps: Deps) -> None:
    """Run the cycle now, which catches up after downtime, and then again and again."""
    while True:
        try:
            await run_watch_cycle(bot, deps)
        except Exception as error:
            logger.error("the watch cycle failed: %s", type(error).__name__)
        await asyncio.sleep(_TICK_SECONDS)
