"""Watches: the daily check of watched companies, and what counts as a change.

A watch keeps its own copy of the report its user knows, the baseline. Only what a source says now, and said
before, is compared: a source that could not be checked keeps its old data in the baseline.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import NamedTuple

import asyncpg
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from pydantic import ValidationError

from company_check import db, messages
from company_check.graph import SOURCES, Deps, Progress
from company_check.models import Refusal, Report, SourceResult
from company_check.presentation import BUCHAREST
from company_check.report import build_report
from company_check.rules import evaluate
from company_check.texts import Lang

# Every watch is checked once a day, from this hour in Romania.
_HOUR = 9
# How often the scheduler looks for watches that are due. It costs one query when none is.
_TICK_SECONDS = 15 * 60
# Flags that only repeat a change of a fact, which has its own message.
_FLAGS_OF_FACTS = frozenset({"inactive_anaf", "not_vat_payer"})

logger = logging.getLogger(__name__)


class Change(NamedTuple):
    kind: str
    values: tuple


# --- The difference ---


def _comparable(result: SourceResult) -> bool:
    return result.status != "failed" and not result.partial


def merge(old: Report, new: Report) -> tuple[Report, Report]:
    """The two reports made comparable: what was known, and what is known now, which is the next baseline.

    A source that cannot be checked now keeps its old data on both sides. One that could not be checked before is
    taken over on both sides, because there is nothing to compare it with. The flags of both are judged on the same
    day, so that time passing is not a change at the company.
    """
    known = {result.source: result for result in old.results}
    found = {result.source: result for result in new.results}
    before, after = [], []
    for source in SOURCES:
        was, now = known[source], found[source]
        after.append(now if _comparable(now) else was)
        before.append(was if _comparable(was) or not _comparable(now) else now)
    day = new.created_at.astimezone(BUCHAREST).date()
    return (
        old.model_copy(update={"results": before, "flags": evaluate(before, day)}),
        new.model_copy(update={"results": after, "flags": evaluate(after, day)}),
    )


def _values(report: Report, source: str, key: str) -> dict[str, object]:
    """The values of one kind of fact, by the number or year in their ids."""
    return {
        fact.id.rpartition(".")[2]: fact.value
        for result in report.results
        if result.source == source
        for fact in result.facts
        if fact.key == key
    }


def _cases(report: Report) -> dict[tuple, dict[str, object]]:
    """The listed court cases by number and court."""
    keys = ("case_number", "case_court", "case_category", "case_date", "case_insolvency")
    by_key = {key: _values(report, "courts", key) for key in keys}
    cases = {}
    for position, number in by_key["case_number"].items():
        case = {key: values.get(position) for key, values in by_key.items()}
        cases[number, case["case_court"]] = case
    return cases


def _new_cases(before: Report, after: Report) -> list[Change]:
    known, found = _cases(before), _cases(after)
    total = _values(before, "courts", "case_count").get("case_count", 0)
    # A list cut short shows the own insolvency cases and then the newest. An older case that moves into it,
    # as others leave, is not new.
    dated = [str(c["case_date"]) for c in known.values() if c["case_insolvency"] != "own" and c["case_date"]]
    oldest = min(dated, default="") if total > len(known) else ""
    return [
        Change("new_case", (number, court, case["case_category"], case["case_date"]))
        for (number, court), case in found.items()
        if (number, court) not in known and (case["case_insolvency"] == "own" or str(case["case_date"]) >= oldest)
    ]


def _years(report: Report) -> set[int]:
    return {
        fact.as_of.year
        for result in report.results
        if result.source == "anaf_financials"
        for fact in result.facts
        if fact.as_of
    }


def diff_reports(old: Report, new: Report) -> list[Change]:
    """What changed at the company. Retrieval dates, wording and order are not changes."""
    before, after = merge(old, new)
    changes = []
    if before.company.name != after.company.name:
        changes.append(Change("name", (before.company.name, after.company.name)))
    for key, kind in (("vat_payer", "vat"), ("inactive", "inactive")):
        was = _values(before, "anaf_company", key).get(key)
        now = _values(after, "anaf_company", key).get(key)
        if was is not None and now is not None and was != now:
            changes.append(Change(kind, (now,)))

    raised = {flag.code for flag in after.flags} - _FLAGS_OF_FACTS
    cleared = {flag.code for flag in before.flags} - _FLAGS_OF_FACTS
    changes += [Change("flag_raised", (f.code,)) for f in after.flags if f.code in raised - cleared]
    changes += [Change("flag_cleared", (f.code,)) for f in before.flags if f.code in cleared - raised]

    statuses = []
    for report in (before, after):
        names = _values(report, "registry", "status")
        statuses.append({code: names.get(n) for n, code in _values(report, "registry", "status_code").items()})
    was, now = statuses
    changes += [Change("status_added", (name,)) for code, name in now.items() if code not in was]
    changes += [Change("status_removed", (name,)) for code, name in was.items() if code not in now]
    changes += _new_cases(before, after)

    known = _years(before)
    newest = max(known, default=0)
    changes += [Change("balance_year", (year,)) for year in sorted(_years(after) - known) if year > newest]
    return changes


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
    """Send one watcher what changed, then record the check. Without delivery, the baseline stays as it was."""
    user_id = watch["user_id"]
    baseline, gone = None, None
    try:
        old = _parse(watch["baseline"])
        if isinstance(outcome, Refusal) and outcome.reason == "not_found":
            if not watch["gone"]:
                name = old.company.name if old else str(cui)
                keyboard = messages.report_keyboard(cui, lang, watched=True)
                await messages.send(bot, user_id, messages.gone_lines(name, cui, lang), keyboard)
                gone = True
        elif isinstance(outcome, Report):
            next_baseline = outcome
            if old:
                if changes := diff_reports(old, outcome):
                    keyboard = messages.report_keyboard(cui, lang, watched=True)
                    await messages.send(bot, user_id, messages.change_lines(outcome, changes, lang), keyboard)
                next_baseline = merge(old, outcome)[1]
            baseline, gone = next_baseline.model_dump_json(), False
    except TelegramForbiddenError:
        logger.info("a user blocked the bot or is deleted: their watches are removed")
        await db.delete_watches(deps.pool, user_id)
        return
    except Exception as error:
        logger.warning("a watch of %d could not be told: %s", cui, type(error).__name__)
        baseline, gone = None, None
    await db.mark_checked(deps.pool, user_id, cui, watch["created_at"], deps.now(), baseline, gone)


async def _no_progress(event: Progress) -> None:
    pass


async def run_watch_cycle(bot: Bot, deps: Deps) -> None:
    """Check every watch that is due, one company after another, and tell the watchers what changed."""
    slot = _last_slot(deps.now())
    users = list(deps.settings.allowed_user_ids)
    for due in await db.fetch_due(deps.pool, slot, users):
        cui, lang = due["cui"], due["lang"]
        try:
            outcome = await build_report(cui, lang, deps, _no_progress, force=True)
        except Exception as error:
            logger.error("the watch check of %d failed: %s", cui, type(error).__name__)
            outcome = None
        if isinstance(outcome, Refusal) and outcome.reason == "daily_limit":
            logger.warning("the daily limit is reached: the other watches wait")
            return
        # Read now, not before the check, which takes a while: a watch may have been removed.
        for watch in await db.fetch_due_watchers(deps.pool, cui, lang, slot, users):
            await _tell(bot, deps, watch, cui, lang, outcome)


async def watch_forever(bot: Bot, deps: Deps) -> None:
    """Run the cycle now, which catches up after downtime, and then again and again."""
    while True:
        try:
            await run_watch_cycle(bot, deps)
        except Exception as error:
            logger.error("the watch cycle failed: %s", type(error).__name__)
        await asyncio.sleep(_TICK_SECONDS)
