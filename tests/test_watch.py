import asyncio
import io
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from facts import (
    CREDITOR,
    HEALTHY_YEAR,
    MORE_FIGURES,
    NOT_OLD,
    OLD_NOTE,
    PERSON,
    SUING,
    SUING_PERSON,
    TODAY,
    company,
    courts,
    creditor_case,
    detailed_courts,
    financials,
    own_case,
    registry,
    registry_of,
    represented,
    sanctions,
    vies,
)
from fakes import CUI, NOW, RISE, fake_bot, settings
from pypdf import PdfReader

from company_check import cli, db, messages, report, views, watch
from company_check.models import Company, Older, Refusal, Report, SourceResult
from company_check.pdf import render_pdf
from company_check.rules import evaluate, facts_by_id
from company_check.texts import TEXTS
from company_check.watch import Change, Watched, begin, follow, run_watch_cycle

NEXT_SLOT = datetime(2026, 12, 24, 7, tzinfo=UTC)  # 09:00 in Romania


def healthy_results(**changed) -> list[SourceResult]:
    results = {
        "anaf_company": company(),
        "anaf_financials": financials({2024: HEALTHY_YEAR, 2025: HEALTHY_YEAR}),
        "courts": courts(),
        "registry": registry((1048, "funcțiune")),
    } | changed
    return list(results.values())


def make(results=None, name="EXEMPLU SRL", created_at=NOW) -> Report:
    results = results or healthy_results()
    return Report(
        company=Company(cui=CUI, name=name, reg_no="J40/1/1997", is_legal_entity=True),
        results=results,
        flags=evaluate(results, created_at.date()),
        sentences=[],
        created_at=created_at,
    )


def diff_reports(old: Report, *later: Report) -> list[Change]:
    """What a watch that began with `old` is told of the last of the later reports."""
    watched = Watched(old, begin(old, old.created_at.date()))
    for new in later:
        changes, watched = follow(watched, new, new.created_at.date())
    return changes


def failed(source) -> SourceResult:
    return SourceResult(source=source, status="failed", facts=[])


def kinds(changes: list[Change]) -> list[tuple]:
    return [(change.kind, *change.values) for change in changes]


# --- What counts as a change ---


def test_retrieval_dates_wording_and_order_are_not_changes():
    old = make(healthy_results(courts=courts(own_case("2025-05-05"), creditor_case())))
    results = healthy_results(courts=courts(creditor_case(), own_case("2025-05-05")))
    later = [
        r.model_copy(update={"facts": [f.model_copy(update={"retrieved_at": NEXT_SLOT}) for f in r.facts[::-1]]})
        for r in results
    ]
    new = make(later, created_at=NEXT_SLOT)

    assert diff_reports(old, new) == []


def test_registry_data_that_gets_old_is_not_a_change():
    old = make(healthy_results(registry=registry_of(NOT_OLD)))
    new = make(healthy_results(registry=registry_of(NOT_OLD)), created_at=NOW + timedelta(days=30))

    assert OLD_NOTE["en"][:50] in "\n".join(views.view(new, "brief", "en"))
    assert diff_reports(old, new) == []


def test_a_source_that_failed_keeps_the_old_data_until_it_can_be_checked():
    old = make(healthy_results(courts=courts(creditor_case())))
    gapped = make(healthy_results(courts=failed("courts")))

    assert diff_reports(old, gapped) == []
    again = make(healthy_results(courts=courts(creditor_case(), own_case("2025-05-05"))))
    changes = kinds(diff_reports(old, gapped, again))
    assert ("flag_raised", "insolvency_case") in changes
    assert ("found_case", "1234/3/2025", "TribunalulBUCURESTI", "Faliment", "2025-05-05") in changes
    assert diff_reports(old, gapped, again, again) == []


@pytest.mark.parametrize(
    ("result", "source"),
    [
        (registry((1070, "insolvență")), "registry"),
        (courts(own_case("2025-05-05")), "courts"),
        (financials({2025: HEALTHY_YEAR | {"total_equity": -1}}), "anaf_financials"),
    ],
)
def test_a_first_full_check_is_told_with_its_flags(result, source):
    gap = SourceResult(source=source, status="failed", facts=[])
    old = make(healthy_results(**{source: gap}))
    new = make(healthy_results(**{source: result}))

    changes = kinds(diff_reports(old, new))

    assert changes[0] == ("first_check", source)
    cases = [("found_case", "1234/3/2025", "TribunalulBUCURESTI", "Faliment", "2025-05-05")] * (source == "courts")
    assert changes[1:] == [("flag_present", flag.code) for flag in new.flags] + cases
    assert diff_reports(old, new, new) == []


def test_a_first_full_check_counts_the_older_cases_it_adds():
    old = make(healthy_results(registry=failed("registry"), courts=failed("courts")))
    new = make(healthy_results(courts=courts(creditor_case("2026-12-23"), numbered("8/1/2024", "2024-01-01"))))

    assert kinds(diff_reports(old, new)) == [
        ("first_check", "courts"),
        ("first_check", "registry"),
        ("new_case", "77/3/2025", "TribunalulCLUJ", "Faliment", "2026-12-23"),
        ("older_cases", 1),
    ]
    assert diff_reports(old, new, new) == []


# --- Court results that are always partial ---


def later(results=None, days=30) -> Report:
    """A report made after the baseline, with its court data dated then."""
    moment = NOW + timedelta(days=days)
    dated = [
        r.model_copy(update={"facts": [f.model_copy(update={"as_of": moment.date()}) for f in r.facts]})
        if r.source == "courts"
        else r
        for r in results
    ]
    return make(dated, created_at=moment)


def partial_courts(*cases, days=30) -> Report:
    return later(healthy_results(courts=courts(*cases, partial=True)), days=days)


def numbered(number, day) -> dict:
    return creditor_case(day) | {"number": number}


@pytest.mark.parametrize("baseline_partial", [True, False])
def test_partial_court_results_report_what_was_filed_since(baseline_partial):
    old = make(healthy_results(courts=courts(numbered("1/1/2026", "2026-12-01"), partial=baseline_partial)))
    new = partial_courts(numbered("2/1/2027", "2027-01-10"), numbered("3/1/2026", "2026-11-01"))

    # After a complete check any case not known then is told, however old.
    older = [] if baseline_partial else [("found_case", "3/1/2026")]
    assert [(c.kind, c.values[0]) for c in diff_reports(old, new)] == [("new_case", "2/1/2027"), *older]


def test_partial_court_results_report_an_unknown_insolvency_case_of_any_age_once():
    old = make(healthy_results(courts=courts(partial=True)))
    older = partial_courts(own_case("2024-05-05", "5/1/2024"), days=30)

    changes = kinds(diff_reports(old, older))

    assert ("flag_raised", "insolvency_case") in changes
    assert ("found_case", "5/1/2024", "TribunalulBUCURESTI", "Faliment", "2024-05-05") in changes
    assert not [c for c in changes if c[0] == "new_case"]
    assert diff_reports(old, older, older) == []


def test_a_partial_result_neither_forgets_cases_nor_clears_flags():
    insolvent = own_case("2025-05-05")
    old = make(healthy_results(courts=courts(insolvent, numbered("1/1/2026", "2026-12-01"), unclear_insolvencies=1)))
    empty = partial_courts(days=30)

    assert diff_reports(old, empty) == []
    again = partial_courts(insolvent, numbered("1/1/2026", "2026-12-01"), days=32)
    assert diff_reports(old, empty, again) == []


def test_cases_are_dated_from_the_last_complete_check_however_many_partial_ones_followed():
    old = make(healthy_results(courts=courts(partial=True)))
    # Filed before the partial check, in a month that it could not search.
    found = partial_courts(numbered("7/1/2027", "2027-01-05"), days=60)

    assert [c.values[0] for c in diff_reports(old, partial_courts(days=30), found)] == ["7/1/2027"]


def test_a_complete_check_after_partial_ones_reports_cases_filed_since_and_flags():
    old = make(healthy_results(courts=courts(partial=True)))
    new = later(healthy_results(courts=courts(numbered("2/1/2027", "2027-01-10"), own_case("2024-05-05", "5/1/2024"))))

    changes = kinds(diff_reports(old, new))

    assert [c[:2] for c in changes[:2]] == [("first_check", "courts"), ("flag_present", "insolvency_case")]
    assert sorted(c[:2] for c in changes[2:]) == [("found_case", "5/1/2024"), ("new_case", "2/1/2027")]


# --- A company that changed its name ---


def test_after_a_rename_the_courts_are_not_compared():
    old = make(healthy_results(courts=courts(own_case("2025-05-05"), creditor_case())))
    new = make(healthy_results(courts=courts(numbered("9/9/2026", "2026-12-20"))), name="ALT NUME SRL")

    assert kinds(diff_reports(old, new)) == [("name", "EXEMPLU SRL", "ALT NUME SRL"), ("courts_renamed",)]
    assert diff_reports(old, new, new) == []


@pytest.mark.parametrize("partial", [False, True])
def test_an_insolvency_case_under_the_new_name_is_named(partial):
    new = make(healthy_results(courts=courts(own_case("2020-05-05"), partial=partial)), name="ALT NUME SRL")

    assert kinds(diff_reports(make(), new))[1:] == [("courts_renamed",), ("flag_present", "insolvency_case")]


def test_the_status_in_a_name_or_its_spelling_is_not_a_rename():
    old = make(healthy_results(courts=courts(creditor_case())))
    new = make(healthy_results(courts=courts()), name="S.C. EXEMPLU S.R.L. - in insolventa")

    assert ("courts_renamed",) not in kinds(diff_reports(old, new))


# --- Balance sheets that leave the years asked for ---

_LOSS = HEALTHY_YEAR | {"net_profit": 0, "net_loss": 5}


@pytest.mark.parametrize(
    ("years", "flag"),
    [
        ({2023: HEALTHY_YEAR | {"total_equity": -1}}, "negative_equity"),
        ({2023: _LOSS}, "net_loss"),
        ({2023: HEALTHY_YEAR, 2024: HEALTHY_YEAR | {"net_revenue": 1}}, "revenue_drop"),
    ],
)
def test_a_year_that_is_no_longer_asked_for_clears_nothing(years, flag):
    old = make(healthy_results(anaf_financials=financials(years)))
    assert flag in [f.code for f in old.flags]
    # In the next year other years are asked for, and the company has filed none of them.
    kept = {year: figures for year, figures in years.items() if year > 2023}
    new = make(healthy_results(anaf_financials=financials(kept)), created_at=datetime(2027, 1, 2, 7, tzinfo=UTC))

    assert diff_reports(old, new) == []
    assert diff_reports(old, new, new) == []


def test_a_flag_is_cleared_only_by_data_that_contradicts_it():
    old = make(
        healthy_results(anaf_financials=financials({2024: HEALTHY_YEAR, 2025: HEALTHY_YEAR | {"net_revenue": 1}}))
    )
    # The newest year has no year before it to compare with.
    gap = make(healthy_results(anaf_financials=financials({2027: HEALTHY_YEAR})), created_at=NOW + timedelta(days=400))
    recovered = make(healthy_results(anaf_financials=financials({2026: HEALTHY_YEAR, 2025: HEALTHY_YEAR})))

    assert ("flag_cleared", "revenue_drop") not in kinds(diff_reports(old, gap))
    assert ("flag_cleared", "revenue_drop") in kinds(diff_reports(old, recovered))


@pytest.mark.parametrize(
    "gone",
    [SourceResult(source="registry", status="not_found", facts=[]), registry()],
)
def test_statuses_that_are_no_longer_there_clear_nothing(gone):
    old = make(healthy_results(registry=registry((1070, "insolvență"))))
    new = make(healthy_results(registry=gone))

    assert diff_reports(old, new) == []
    assert diff_reports(old, new, old) == []


def test_flags_raised_and_cleared():
    loss = HEALTHY_YEAR | {"net_profit": 0, "net_loss": 5}
    old = make(healthy_results(anaf_financials=financials({2025: loss})))
    new = make(healthy_results(anaf_financials=financials({2025: HEALTHY_YEAR | {"total_equity": -1}})))

    assert kinds(diff_reports(old, new)) == [("flag_raised", "negative_equity"), ("flag_cleared", "net_loss")]


def test_a_new_case_is_known_by_its_number_and_court():
    old = make(healthy_results(courts=courts(creditor_case())))
    elsewhere = creditor_case() | {"court": "TribunalulIASI"}
    new = make(healthy_results(courts=courts(elsewhere, creditor_case())))

    assert kinds(diff_reports(old, new)) == [("found_case", "77/3/2025", "TribunalulIASI", "Faliment", "2025-05-05")]


@pytest.mark.parametrize("partial", [False, True])
def test_a_filing_date_in_the_future_does_not_make_a_case_new(partial):
    """Such dates are mistyped. The search that finds these cases came later than some watches."""
    old = make(healthy_results(courts=courts(partial=partial)))
    future = creditor_case("2062-01-01")
    new = make(healthy_results(courts=courts(future)))

    assert kinds(diff_reports(old, new)) in (
        [("misdated_case", "77/3/2025", "TribunalulCLUJ", "Faliment", "2062-01-01")],
        [
            ("first_check", "courts"),
            ("misdated_case", "77/3/2025", "TribunalulCLUJ", "Faliment", "2062-01-01"),
        ],
    )
    assert diff_reports(old, new, new) == []
    text = "\n".join(messages.change_lines(new, diff_reports(old, new), "en")).replace("\u2060", "")
    assert "Court case found, with a filing date in the future: 77/3/2025" in text
    assert "New court case" not in text and "Matched by name." in text


def test_registry_statuses():
    old = make(healthy_results(registry=registry((1048, "funcțiune"), (9001, "veche"))))
    new = make(healthy_results(registry=registry((9002, "nouă"), (1048, "funcțiune"))))

    assert kinds(diff_reports(old, new)) == [("status_added", "nouă"), ("status_removed", "veche")]


def partly(result: SourceResult) -> SourceResult:
    return result.model_copy(update={"partial": True})


OPERATING, INSOLVENT, OLD_STATUS = (1048, "funcțiune"), (1070, "insolvență"), (9001, "veche")


def test_a_partial_registry_result_adds_statuses_and_removes_none():
    old = make(healthy_results(registry=registry(OPERATING, OLD_STATUS)))
    new = make(healthy_results(registry=partly(registry(INSOLVENT, OPERATING))))

    told = [("flag_raised", "insolvency_status"), ("status_added", "insolvență")]
    assert kinds(diff_reports(old, new)) == told
    # Once, and what a full result then lacks is told as before.
    assert kinds(diff_reports(old, new, new)) == []
    full = make(healthy_results(registry=registry(OPERATING, INSOLVENT)))
    assert kinds(diff_reports(old, new, full)) == [("status_removed", "veche")]


def test_a_baseline_holds_each_status_once():
    report = make(healthy_results(registry=registry(OPERATING, OLD_STATUS)))
    watched = Watched(report, begin(report, NOW.date()))
    for statuses in [(INSOLVENT, OPERATING)] * 3 + [(OLD_STATUS, (9002, "nouă"), INSOLVENT)] * 2:
        new = make(healthy_results(registry=partly(registry(*statuses))))
        _, watched = follow(watched, new, NOW.date())

    facts = watched.baseline.results[3].facts
    assert [fact.value for fact in facts if fact.key == "status_code"] == [1048, 9001, 1070, 9002]
    assert [fact.value for fact in facts if fact.key == "status"] == ["funcțiune", "veche", "insolvență", "nouă"]
    assert len({fact.id for fact in facts}) == 8


def test_a_partial_registry_result_can_follow_another():
    old = make(healthy_results(registry=partly(registry(OPERATING))))
    new = make(healthy_results(registry=partly(registry((9002, "nouă")))))

    assert kinds(diff_reports(old, new)) == [("status_added", "nouă")]
    assert kinds(diff_reports(old, new, old, new)) == []


def test_a_partial_registry_result_can_follow_one_without_statuses():
    nothing = SourceResult(source="registry", status="not_found", facts=[])
    new = make(healthy_results(registry=partly(registry(OPERATING))))

    assert kinds(diff_reports(make(healthy_results(registry=nothing)), new)) == [("status_added", "funcțiune")]


def test_the_first_partial_registry_result_raises_flags_but_calls_no_status_new():
    old = make(healthy_results(registry=failed("registry")))
    new = make(healthy_results(registry=partly(registry(OPERATING, INSOLVENT))))

    assert kinds(diff_reports(old, new)) == [("flag_raised", "insolvency_status")]
    assert kinds(diff_reports(old, new, new)) == []


def test_the_details_of_a_report_are_no_change():
    old = make(healthy_results(courts=courts(*[creditor_case() | {"number": f"{n}/3/2025"} for n in range(7)])))
    new_registry = registry(OPERATING).model_copy(update={"representatives": represented()})
    figures = financials({2024: HEALTHY_YEAR | MORE_FIGURES, 2025: HEALTHY_YEAR | MORE_FIGURES})
    new = make(healthy_results(courts=detailed_courts(), registry=new_registry, anaf_financials=figures))

    assert diff_reports(old, new) == []
    assert diff_reports(new, old) == []


async def test_a_baseline_keeps_no_names(work, sources):
    await work.add(1)
    sources.results["courts"] = detailed_courts()
    sources.results["registry"] = registry(OPERATING).model_copy(update={"representatives": represented()})

    await work.run()

    stored = await work.deps.pool.fetchval("SELECT baseline::text FROM watch")
    assert "funcțiune" in stored
    assert not [name for name in (SUING, SUING_PERSON, CREDITOR, PERSON) if name in stored]


async def test_a_baseline_keeps_no_older_years(work, sources):
    sources.older = Older(facts=financials({2015: HEALTHY_YEAR}).facts, since=2008)

    async def stored() -> str:
        return await work.deps.pool.fetchval("SELECT baseline::text FROM watch")

    await work.add(1)
    built = await report.load_latest(work.deps.pool, CUI, "en")
    assert built.result("anaf_financials").older == sources.older
    assert '"older"' not in watch.first_baseline(built)

    await work.run()

    assert (await work.baseline(1)).created_at == NEXT_SLOT
    assert '"older"' not in await stored()


def test_vat_inactivity_and_name():
    new = make(healthy_results(anaf_company=company(vat_payer=False, inactive=True)), name="ALT SRL")

    assert kinds(diff_reports(make(), new)) == [
        ("name", "EXEMPLU SRL", "ALT SRL"),
        ("vat", False),
        ("inactive", True),
        ("courts_renamed",),
    ]
    assert kinds(diff_reports(new, make())) == [
        ("name", "ALT SRL", "EXEMPLU SRL"),
        ("vat", True),
        ("inactive", False),
        ("courts_renamed",),
    ]


def test_a_new_balance_sheet_year():
    old = make(healthy_results(anaf_financials=financials({2023: HEALTHY_YEAR, 2024: HEALTHY_YEAR})))
    new = make(healthy_results(anaf_financials=financials({2024: HEALTHY_YEAR, 2025: HEALTHY_YEAR})))

    assert kinds(diff_reports(old, new)) == [("flag_cleared", "no_recent_balance_sheet"), ("balance_year", 2025)]
    # The oldest year leaves the three that are asked for, which is not news.
    three = make(healthy_results(anaf_financials=financials(dict.fromkeys([2023, 2024, 2025], HEALTHY_YEAR))))
    assert diff_reports(three, new) == []


def test_dates_that_pass_are_not_changes():
    # By 2028 the case is older than three years, and the balance sheet for 2026 is expected.
    later = datetime(2028, 12, 24, 7, tzinfo=UTC)
    results = healthy_results(courts=courts(own_case("2025-05-05")))
    old = make(results)
    new = make(results, created_at=later)
    assert old.flags != new.flags

    assert diff_reports(old, new) == []


# --- The daily cycle ---


class Clockwork:
    """A watched company, the bot that tells about it, and the cycle run at a given time."""

    def __init__(self, deps, sources, claude, clock):
        self.sources, self.claude, self.clock = sources, claude, clock
        self.claude.answers = [[RISE] for _ in range(50)]
        self.deps = replace(deps, settings=settings(allowed_user_ids=[1, 2, 3]))
        self.bot = fake_bot()

    async def add(self, user_id, lang="en", cui=CUI):
        built = await report.build_report(cui, lang, self.deps, _no_progress, force=True)
        await db.save_watch(self.deps.pool, user_id, cui, lang, built.model_dump_json(), self.clock.now)

    async def run(self, at=NEXT_SLOT):
        self.clock.now = at
        self.sources.calls.clear()
        self.bot.session.requests.clear()
        await run_watch_cycle(self.bot, self.deps)

    def told(self) -> list[int]:
        return [message.chat_id for message in self.bot.session.of(SendMessage)]

    def checks(self) -> int:
        return self.sources.called().count("anaf_company")

    async def baseline(self, user_id) -> Report:
        rows = await db.fetch_watches(self.deps.pool, user_id)
        return Report.model_validate_json(rows[0]["baseline"])

    def lose_money(self):
        loss = HEALTHY_YEAR | {"net_profit": 0, "net_loss": 5}
        self.sources.results["anaf_financials"] = financials({2024: HEALTHY_YEAR, 2025: loss})


async def _no_progress(event):
    pass


@pytest.fixture
def work(deps, sources, claude, clock):
    return Clockwork(deps, sources, claude, clock)


async def test_a_change_is_told_once(work):
    await work.add(1)
    work.lose_money()

    await work.run()

    assert work.told() == [1]
    message = work.bot.session.of(SendMessage)[0]
    assert "Net loss" in message.text and "EXEMPLU" in message.text
    assert message.link_preview_options.is_disabled
    await work.run(NEXT_SLOT + timedelta(days=1))
    assert work.checks() == 1 and work.told() == []


async def test_without_a_change_nothing_is_sent_and_the_baseline_moves_on(work):
    await work.add(1)

    await work.run()

    assert work.told() == []
    assert (await work.baseline(1)).created_at == NEXT_SLOT


async def test_each_watch_is_checked_once_a_day_from_nine_o_clock(work):
    await work.add(1)

    await work.run(NEXT_SLOT - timedelta(minutes=1))
    assert work.checks() == 0
    await work.run(NEXT_SLOT)
    assert work.checks() == 1
    await work.run(NEXT_SLOT + timedelta(hours=23))
    assert work.checks() == 0
    # After days of downtime it is one check, not one for each day missed.
    await work.run(NEXT_SLOT + timedelta(days=5, hours=2))
    assert work.checks() == 1
    await work.run(NEXT_SLOT + timedelta(days=5, hours=3))
    assert work.checks() == 0


async def test_the_nine_o_clock_is_romanian_in_summer_too(work):
    work.clock.now = datetime(2027, 6, 1, 12, tzinfo=UTC)
    await work.add(1)

    await work.run(datetime(2027, 6, 2, 5, 59, tzinfo=UTC))
    assert work.checks() == 0
    await work.run(datetime(2027, 6, 2, 6, tzinfo=UTC))
    assert work.checks() == 1


async def test_a_company_is_built_once_per_language(work):
    await work.add(1)
    await work.add(2)
    await work.add(3, "ro")
    work.lose_money()

    await work.run()

    assert work.checks() == 2
    assert sorted(work.told()) == [1, 2, 3]
    assert "Pierdere netă" in next(m.text for m in work.bot.session.of(SendMessage) if m.chat_id == 3)


async def test_a_user_who_blocked_the_bot_loses_their_watches_and_the_others_are_told(work):
    await work.add(1)
    await work.add(1, cui=1590082)
    await work.add(2)
    work.lose_money()
    work.bot.session.fail = lambda method: (
        TelegramForbiddenError(method, "bot was blocked by the user") if method.chat_id == 1 else None
    )

    await work.run()

    assert 2 in work.told()
    assert await db.fetch_watches(work.deps.pool, 1) == []
    assert len(await db.fetch_watches(work.deps.pool, 2)) == 1


async def test_a_message_that_could_not_be_sent_is_tried_again_the_next_day(work):
    await work.add(1)
    work.lose_money()
    work.bot.session.fail = lambda method: TelegramBadRequest(method, "Bad Request: chat not found")

    await work.run()
    assert (await work.baseline(1)).created_at == NOW
    await work.run(NEXT_SLOT + timedelta(minutes=30))
    assert work.checks() == 0

    work.bot.session.fail = lambda method: None
    await work.run(NEXT_SLOT + timedelta(days=1))
    assert work.told() == [1]


async def test_the_flood_limit_is_waited_out(work, monkeypatch):
    waited = []

    async def sleep(seconds):
        waited.append(seconds)

    monkeypatch.setattr(messages.asyncio, "sleep", sleep)
    await work.add(1)
    work.lose_money()
    errors = [TelegramRetryAfter(SendMessage(chat_id=1, text="x"), "Too Many Requests", 7)]
    work.bot.session.fail = lambda method: errors.pop() if errors else None

    await work.run()

    assert waited == [7]
    assert work.told() == [1, 1]
    assert (await work.baseline(1)).created_at == NEXT_SLOT


@pytest.mark.parametrize("failure", ["refusal", "error"])
async def test_a_check_without_a_report_leaves_the_baseline(work, failure, monkeypatch):
    await work.add(1)
    if failure == "refusal":
        work.sources.results["anaf_company"] = failed("anaf_company")
    else:

        async def build_report(*args, **kwargs):
            raise OSError

        monkeypatch.setattr(watch, "build_report", build_report)

    await work.run()

    assert work.told() == []
    assert (await work.baseline(1)).created_at == NOW


async def test_at_the_daily_limit_the_cycle_stops_and_goes_on_later(work):
    await work.add(1)
    work.clock.now += timedelta(minutes=1)
    await work.add(2, cui=1590082)
    work.deps = replace(work.deps, settings=settings(allowed_user_ids=[1, 2], daily_reports_total=1))
    work.clock.today = TODAY + timedelta(days=1)

    await work.run()
    assert work.checks() == 1
    await work.run(NEXT_SLOT + timedelta(minutes=15))
    assert work.checks() == 0

    work.clock.today = TODAY + timedelta(days=2)
    await work.run(NEXT_SLOT + timedelta(hours=1))
    assert work.checks() == 1
    assert work.sources.calls[0][1] == 1590082


async def test_users_who_are_no_longer_allowed_are_skipped(work):
    await work.add(1)
    await work.add(4, cui=1590082)
    work.lose_money()

    await work.run()

    assert work.checks() == 1
    assert work.told() == [1]
    assert len(await db.fetch_watches(work.deps.pool, 4)) == 1


async def test_a_company_that_is_gone_is_told_once(work):
    await work.add(1)
    work.sources.results["anaf_company"] = SourceResult(source="anaf_company", status="not_found", facts=[])

    await work.run()
    assert work.told() == [1]
    assert (await work.baseline(1)).created_at == NOW
    await work.run(NEXT_SLOT + timedelta(days=1))
    assert work.checks() == 1 and work.told() == []


async def test_a_stored_baseline_that_no_longer_parses_is_replaced(work):
    await work.add(1)
    await work.deps.pool.execute("""UPDATE watch SET baseline = '{"old": "shape"}'""")

    await work.run()

    assert work.told() == []
    assert (await work.baseline(1)).created_at == NEXT_SLOT


async def test_the_scheduler_runs_again_and_outlives_an_error(monkeypatch):
    ran = []

    async def cycle(bot, deps):
        ran.append(True)
        if len(ran) == 1:
            raise OSError
        if len(ran) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(watch, "run_watch_cycle", cycle)
    monkeypatch.setattr(watch, "_TICK_SECONDS", 0)

    with pytest.raises(asyncio.CancelledError):
        await watch.watch_forever(None, None)
    assert len(ran) == 3


def test_a_change_message_is_dated_labelled_and_escaped():
    new = make(healthy_results(courts=courts(own_case("2025-05-05"))), name="<b>ALT</b>")

    text = "\n".join(messages.change_lines(new, diff_reports(make(), new), "en"))

    assert "&lt;b&gt;" in text and "<b>ALT" not in text
    assert "Matched by name." in text
    assert "Informational only." in text
    assert "23 December 2026" in text


def test_the_registry_date_is_not_a_change():
    moved = registry((1048, "funcțiune"))
    moved = moved.model_copy(update={"facts": [f.model_copy(update={"as_of": date(2027, 1, 3)}) for f in moved.facts]})

    assert diff_reports(make(), make(healthy_results(registry=moved))) == []


def test_a_partial_result_after_a_failed_one_tells_only_of_own_insolvency_cases():
    old = make(healthy_results(courts=failed("courts"), anaf_financials=failed("anaf_financials")))
    loss = financials({2025: _LOSS}, partial=True)
    new = later(
        healthy_results(courts=courts(own_case("2024-05-05"), creditor_case(), partial=True), anaf_financials=loss)
    )

    changes = kinds(diff_reports(old, new))

    assert [c[0] for c in changes] == ["flag_raised", "found_case"]
    assert changes[0] == ("flag_raised", "insolvency_case")
    assert diff_reports(old, new, new) == []


@pytest.mark.parametrize(("asked", "told_again"), [(300, False), (301, True)])
async def test_the_cycle_waits_five_minutes_at_most(work, monkeypatch, asked, told_again):
    async def sleep(seconds):
        pass

    monkeypatch.setattr(messages.asyncio, "sleep", sleep)
    await work.add(1)
    work.lose_money()
    errors = [TelegramRetryAfter(SendMessage(chat_id=1, text="x"), "Too Many Requests", asked)]
    work.bot.session.fail = lambda method: errors.pop() if errors else None

    await work.run()

    # Beyond that it counts as not sent: the watch and its baseline stay for the next day.
    assert (await work.baseline(1)).created_at == (NOW if told_again else NEXT_SLOT)
    await work.run(NEXT_SLOT + timedelta(days=1))
    assert work.told() == ([1] if told_again else [])


async def test_stopping_while_an_alert_is_sent_does_not_repeat_it(work):
    await work.add(1)
    work.lose_money()
    sending, release = asyncio.Event(), asyncio.Event()
    make_request = work.bot.session.make_request

    async def slow(bot, method, timeout=None):  # noqa: ASYNC109 - aiogram's signature
        sending.set()
        await release.wait()
        return await make_request(bot, method, timeout)

    work.bot.session.make_request = slow
    cycle = asyncio.create_task(work.run())
    await sending.wait()

    cycle.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await cycle

    assert (await work.baseline(1)).created_at == NEXT_SLOT


async def test_a_send_that_hangs_does_not_hold_up_the_stop(work, monkeypatch):
    monkeypatch.setattr(watch, "_SEND_ON_STOP_SECONDS", 0.05)
    await work.add(1)
    work.lose_money()
    sending = asyncio.Event()

    async def hang(bot, method, timeout=None):  # noqa: ASYNC109 - aiogram's signature
        sending.set()
        await asyncio.Event().wait()

    work.bot.session.make_request = hang
    cycle = asyncio.create_task(work.run())
    await sending.wait()

    cycle.cancel()
    async with asyncio.timeout(5):
        with pytest.raises(asyncio.CancelledError):
            await cycle

    assert (await work.baseline(1)).created_at == NOW


async def test_the_buttons_of_a_sent_alert(work):
    await work.add(1)
    work.lose_money()

    await work.run()

    (message,) = work.bot.session.of(SendMessage)
    stamp = messages.stamp(await work.baseline(1))
    buttons = [[button.callback_data for button in row] for row in message.reply_markup.inline_keyboard]
    # Nothing that would replace the alert.
    assert buttons == [[f"report:{CUI}:en"], [f"pdf:{CUI}:en", f"unwatch:{CUI}:en:{stamp}"]]
    assert "Checked on " in message.text


async def test_a_company_that_is_found_again_is_told_once(work):
    await work.add(1)
    found = work.sources.results["anaf_company"]
    work.sources.results["anaf_company"] = SourceResult(source="anaf_company", status="not_found", facts=[])
    await work.run()
    work.sources.results["anaf_company"] = found

    await work.run(NEXT_SLOT + timedelta(days=1))

    (message,) = work.bot.session.of(SendMessage)
    assert TEXTS["en"]["change.found_again"] in message.text
    await work.run(NEXT_SLOT + timedelta(days=2))
    assert work.told() == []


async def test_a_source_that_is_not_monitored_is_told_after_a_week(work):
    await work.add(1)
    work.sources.results["courts"] = failed("courts")
    heard = []
    for day in range(9):
        await work.run(NEXT_SLOT + timedelta(days=day))
        heard.append([message.text for message in work.bot.session.of(SendMessage)])

    assert [len(texts) for texts in heard] == [0, 0, 0, 0, 0, 0, 1, 0, 0]
    assert "Court cases" in heard[6][0] and "not monitored" in heard[6][0]


async def test_a_watch_table_from_before_gets_the_new_column(pool):
    await pool.execute("ALTER TABLE watch DROP COLUMN memory")

    await db.init_schema(pool)
    await db.init_schema(pool)

    assert await pool.fetchval("SELECT memory FROM watch") is None


@pytest.mark.parametrize("outage", ["unavailable", "raises", "daily_limit"])
async def test_a_company_that_cannot_be_checked_for_a_week_is_told_once(work, monkeypatch, outage):
    await work.add(1)

    async def build(*args, **kwargs):
        if outage == "raises":
            raise RuntimeError("secret words")
        return Refusal(reason=outage)

    monkeypatch.setattr(watch, "build_report", build)
    heard = []
    for day in range(9):
        await work.run(NEXT_SLOT + timedelta(days=day))
        heard.append([message.text for message in work.bot.session.of(SendMessage)])

    assert [len(texts) for texts in heard] == [0, 0, 0, 0, 0, 0, 1, 0, 0]
    assert "could not be checked since 24 December 2026" in heard[6][0]
    checked = await work.deps.pool.fetchval("SELECT checked_at FROM watch")
    # A watch that waits for the daily limit is still due.
    assert (checked < NEXT_SLOT) == (outage == "daily_limit")


async def test_the_daily_limit_leaves_every_waiting_watch_followed(work):
    await work.add(1)
    await work.add(1, cui=1590082)
    work.deps = replace(work.deps, settings=settings(allowed_user_ids=[1], daily_reports_total=0))

    await work.run()

    rows = await work.deps.pool.fetch("SELECT memory FROM watch")
    memories = [watch.Memory.model_validate_json(row["memory"]) for row in rows]
    assert [memory.company.worse_since for memory in memories] == [date(2026, 12, 24)] * 2


# --- The memory of a watch ---


def as_stored_before(built: Report, count: int | None = None) -> str:
    """The report as an earlier version stored it: without keys, and perhaps with more cases than it lists."""
    data = built.model_dump(mode="json")
    for result in data["results"]:
        del result["case_keys"]
        for stored in result["facts"]:
            if stored["key"] == "case_count" and count:
                stored["value"] = count
    return json.dumps(data)


def lots(count: int) -> list[dict]:
    return [numbered(f"{n}/7/2025", "2025-07-07") for n in range(1, count + 1)]


@pytest.mark.parametrize("earlier_version", [True, False])
async def test_a_watch_without_a_memory_takes_it_from_its_baseline(work, earlier_version):
    work.sources.results["courts"] = courts(*lots(3))
    await work.add(1)
    if earlier_version:
        built = await work.baseline(1)
        await work.deps.pool.execute("UPDATE watch SET baseline = $1", as_stored_before(built))
    work.sources.results["courts"] = courts(numbered("9/9/2026", "2026-12-23"), *lots(3))

    await work.run()

    (message,) = work.bot.session.of(SendMessage)
    text = message.text.replace("\u2060", "")
    assert "New court case: 9/9/2026" in text and "7/2025" not in text
    await work.run(NEXT_SLOT + timedelta(days=1))
    assert work.told() == []


async def test_old_cases_beyond_the_list_of_an_earlier_version_are_counted_not_told(work):
    work.sources.results["courts"] = courts(*lots(20))
    await work.add(1)
    await work.deps.pool.execute("UPDATE watch SET baseline = $1", as_stored_before(await work.baseline(1), count=30))
    work.sources.results["courts"] = courts(*lots(30))

    await work.run()

    (message,) = work.bot.session.of(SendMessage)
    text = message.text.replace("\u2060", "")
    assert TEXTS["en"]["change.older_cases"].format(count=10) in text
    assert "7/2025" not in text and "first time" not in text
    await work.run(NEXT_SLOT + timedelta(days=1))
    assert work.told() == []


async def test_a_stored_memory_that_no_longer_parses_is_taken_from_the_baseline_again(work):
    work.sources.results["courts"] = courts(own_case("2025-05-05"), *lots(3))
    await work.add(1)
    await work.run()
    await work.deps.pool.execute("""UPDATE watch SET memory = '{"old": "shape"}'""")

    await work.run(NEXT_SLOT + timedelta(days=1))

    assert work.told() == []


async def test_a_watch_of_thousands_of_cases_stays_small(work):
    work.sources.results["courts"] = courts(*lots(5000))
    await work.add(1)

    await work.run()

    row = await work.deps.pool.fetchrow("SELECT baseline, memory FROM watch")
    assert '"4999/7/2025"' in row["memory"] and '"4999/7/2025"' not in row["baseline"]
    assert len(row["memory"]) < 100_000


def test_the_keys_of_cases_are_shown_nowhere():
    built = make(healthy_results(courts=courts(*lots(30))))

    pages = PdfReader(io.BytesIO(render_pdf(built, "en"))).pages
    shown = [
        *("\n".join(views.view(built, section, "en")) for section in ("brief", *messages.SECTIONS)),
        cli._report_text(built, "en", details=True),
        "".join(page.extract_text() for page in pages),
        # What the prompt and the summary are made from.
        str(facts_by_id(built.results)),
    ]

    assert "20/7/2025" in shown[-1]
    assert not any("21/7/2025" in view.replace("\u2060", "") for view in shown)


async def test_a_check_that_cannot_be_recorded_does_not_hold_up_the_others(work, monkeypatch, caplog):
    await work.add(1)
    await work.add(2)
    work.lose_money()
    record = db.mark_checked

    async def mark(pool, user_id, *args):
        if user_id == 1:
            raise OSError("secret words")
        await record(pool, user_id, *args)

    monkeypatch.setattr(db, "mark_checked", mark)

    await work.run()

    assert work.told() == [1, 2]
    assert (await work.baseline(2)).created_at == NEXT_SLOT
    assert "OSError" in caplog.text and "secret" not in caplog.text


# --- Sources that watches do not follow ---


@pytest.mark.parametrize("before", [None, vies(), failed("vies")])
@pytest.mark.parametrize("after", [vies(), vies(False), failed("vies"), vies().model_copy(update={"partial": True})])
def test_a_source_that_is_not_watched_is_never_told_about(before, after):
    old = make(healthy_results(**({"vies": before} if before else {})))
    watched = Watched(old, begin(old, NOW.date()))
    assert "vies" not in watched.memory.sources

    # Longer than a watched source may be missing before that is told.
    for days in range(1, 10):
        now = NOW + timedelta(days=days)
        changes, watched = follow(watched, make(healthy_results(vies=after), created_at=now), now.date())
        assert changes == []

    assert "vies" not in watched.memory.sources
    assert watched.baseline.result("vies") is None


def test_a_watch_whose_baseline_was_lost_starts_again_without_them():
    lost = Watched(None, begin(make(), NOW.date()))

    changes, watched = follow(lost, make(healthy_results(vies=failed("vies"))), NOW.date())

    assert changes == [] and watched.baseline.result("vies") is None and "vies" not in watched.memory.sources


def test_new_facts_of_the_tax_status_are_not_changes():
    told = {"vat_since": "1994-07-01", "vat_cash": True, "vat_split": True, "e_invoice": True}

    assert diff_reports(make(), make(healthy_results(anaf_company=company(**told)))) == []


@pytest.mark.parametrize("answer", [vies(), failed("vies")])
async def test_a_stored_watch_from_before_a_source_is_not_alerted(work, answer):
    await work.add(1)
    row = await work.deps.pool.fetchrow("SELECT baseline FROM watch")
    stored = Report.model_validate_json(row["baseline"])
    old = stored.model_copy(update={"results": [r for r in stored.results if r.source != "vies"]})
    await work.deps.pool.execute("UPDATE watch SET baseline = $1", old.model_dump_json(exclude=watch.DETAILS))
    work.sources.results["vies"] = answer

    await work.run()

    assert work.told() == []
    assert (await work.baseline(1)).created_at == NEXT_SLOT


SANCTIONS = [None, sanctions(), sanctions(1), sanctions(1, partial=True), failed("sanctions")]


@pytest.mark.parametrize("before", SANCTIONS)
@pytest.mark.parametrize("after", SANCTIONS[1:])
def test_a_name_on_the_sanctions_list_is_never_told_or_kept_by_a_watch(before, after):
    """Also not when it appears, disappears or cannot be checked, or if a baseline has it."""
    old = make(healthy_results(**({"sanctions": before} if before else {})))
    watched = Watched(old, begin(old, NOW.date()))

    for days in range(1, 10):
        now = NOW + timedelta(days=days)
        changes, watched = follow(watched, make(healthy_results(sanctions=after), created_at=now), now.date())
        assert changes == []
        assert "sanctions" not in watched.baseline.model_dump_json() + watched.memory.model_dump_json()


@pytest.mark.parametrize("result", SANCTIONS)
def test_a_new_watch_keeps_only_what_is_watched(result):
    loss = HEALTHY_YEAR | {"net_profit": 0, "net_loss": 5}
    seen = make(healthy_results(anaf_financials=financials({2025: loss}), **({"sanctions": result} if result else {})))

    stored = watch.first_baseline(seen)

    assert "sanctions" not in stored
    baseline = Report.model_validate_json(stored)
    assert [flag.code for flag in baseline.flags] == ["net_loss"]
    assert [found.source for found in baseline.results] == list(watch.WATCHED_SOURCES)


async def test_a_watch_is_not_alerted_when_the_name_gets_on_the_sanctions_list_or_off_it(work):
    await work.add(1)

    for days, matches in enumerate((1, 0)):
        work.sources.results["sanctions"] = sanctions(matches)
        await work.run(NEXT_SLOT + timedelta(days=days))
        assert work.told() == []
        assert "sanctions" not in (await work.baseline(1)).model_dump_json()


def test_a_watch_does_not_report_older_years():
    bad = financials({2015: HEALTHY_YEAR | {"net_loss": 5, "total_equity": -5}}).facts
    newer = healthy_results()[1]
    old = make(healthy_results(anaf_financials=newer.model_copy(update={"older": Older(facts=[], since=2008)})))
    new = make(healthy_results(anaf_financials=newer.model_copy(update={"older": Older(facts=bad, since=2008)})))

    assert diff_reports(old, new) == []


async def test_a_baseline_keeps_no_risk_level(work, sources):
    async def stored() -> str:
        return await work.deps.pool.fetchval("SELECT baseline::text FROM watch")

    await work.add(1)
    built = await report.load_latest(work.deps.pool, CUI, "en")
    assert built.risk is not None
    assert '"risk"' not in watch.first_baseline(built)

    await work.run()

    assert (await work.baseline(1)).created_at == NEXT_SLOT
    assert '"risk"' not in await stored()
