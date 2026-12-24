import html
import re
from datetime import UTC, date, datetime

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from facts import HEALTHY_YEAR, TODAY, company, courts, financials, own_case, registry
from fakes import CUI

from company_check import messages
from company_check.find import Found, Match
from company_check.models import Company, Report, SourceResult
from company_check.rules import evaluate
from company_check.summary import template_summary
from company_check.texts import TEXTS
from company_check.watch import Change

HOSTILE = 'SC <a href="x">@someone</a> www.evil.com #tag /start $USD 0722 123 456 & \x1b\u202eCO SRL'


def make(name="EXEMPLU SRL", results=None, lang="en") -> Report:
    results = results or [
        company(name=name),
        financials({2025: HEALTHY_YEAR}),
        courts(own_case("2025-05-05")),
        registry((1048, "funcțiune"), (9001, name)),
    ]
    flags = evaluate(results, TODAY)
    return Report(
        company=Company(cui=CUI, name=name, reg_no="J40/1/1997", is_legal_entity=True),
        results=results,
        flags=flags,
        sentences=template_summary(results, flags, lang),
        created_at=datetime(2026, 12, 23, 10, tzinfo=UTC),
    )


def shown(lines) -> str:
    """What the reader sees: no tags, no entities, none of the invisible joiners."""
    return html.unescape(re.sub(r"<[^>]+>", "", "\n".join(lines))).replace("\u2060", "")


def outside_code(lines) -> str:
    return re.sub(r"<code>.*?</code>", "", "\n".join(lines))


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_brief(lang):
    report = make(lang=lang)

    lines = messages.brief(report, lang)

    text = shown(lines)
    assert "<code>EXEMPLU SRL</code>" in lines[0]
    assert str(CUI) in text
    for flag in report.flags:
        assert TEXTS[lang][f"flag.{flag.code}.title"] in text
        assert TEXTS[lang][f"severity.{flag.severity}"] in text
    for sentence in report.sentences:
        assert sentence.text in text
    assert TEXTS[lang]["report.disclaimer"] in text
    assert ("23.12.2026" if lang == "ro" else "23 December 2026") in text


def test_source_text_is_cleaned_escaped_and_cannot_link_or_mention():
    for lines in (messages.brief(make(HOSTILE), "en"), messages.sources_view(make(HOSTILE), "en")):
        text = "\n".join(lines)
        assert "\x1b" not in text and "\u202e" not in text
        assert '<a href="x">' not in text
        rest = outside_code(lines)
        for trigger in (r"@\w", r"#\w", r"\$\w", r"\bwww\.\w", r"\.com\b", r"(?<![<\w\"/:.])/start", r"\d{3} \d{3}"):
            assert not re.search(trigger, re.sub(r'<a href="[^"]*">[^<]*</a>', "", rest)), trigger
    # Still readable.
    brief = shown(messages.brief(make(HOSTILE), "en"))
    assert "@someone" in brief and "www.evil.com" in brief and "0722 123 456" in brief


def test_the_sources_view():
    results = [
        company(),
        SourceResult(source="anaf_financials", status="failed", facts=[]),
        courts(partial=True),
        registry((1048, "funcțiune")),
    ]

    lines = messages.sources_view(make(results=results), "en")

    text = shown(lines)
    assert "Company status" not in text
    for expected in (
        "ANAF company status: checked",
        "ANAF balance sheets: could not be checked",
        "Court cases: checked only in part",
        "Trade registry statuses: checked",
        "Matched by name.",
        "Fetched over an unencrypted connection.",
        "retrieved 23 December 2026",
        "data of 23 December 2026",
        TEXTS["en"]["report.disclaimer"],
    ):
        assert expected in text, expected
    assert '<a href="https://source.example/page">source.example</a>' in "\n".join(lines)


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_no_flags_is_not_said_of_what_could_not_be_checked(lang):
    clean = [company(), financials({2025: HEALTHY_YEAR}), courts(), registry((1048, "funcțiune"))]
    unchecked = [*clean[:3], SourceResult(source="registry", status="failed", facts=[])]

    assert TEXTS[lang]["report.no_flags"] in messages.brief(make(results=clean, lang=lang), lang)
    brief = messages.brief(make(results=unchecked, lang=lang), lang)
    assert TEXTS[lang]["report.no_flags"] not in brief and TEXTS[lang]["report.no_flags.gaps"] in brief


def test_a_page_is_listed_once_though_each_fact_has_its_own_time():
    result = company()
    facts = [
        fact.model_copy(update={"retrieved_at": datetime(2026, 12, 23, 10, 0, 0, n, tzinfo=UTC)})
        for n, fact in enumerate(result.facts)
    ]

    lines = messages.sources_view(make(results=[result.model_copy(update={"facts": facts})]), "en")

    assert sum("<a href=" in line for line in lines) == 1


def test_long_texts_are_split_between_lines():
    statuses = [(2000 + n, f"stare {n} " + "😀 cuvânt & <x> " * 30) for n in range(30)]
    report = make("N" * 9000, results=[company(), registry(*statuses)])

    for lines in (messages.brief(report, "en"), messages.sources_view(report, "en")):
        parts = messages.split(lines)
        for part in parts:
            visible = html.unescape(re.sub(r"<[^>]+>", "", part))
            assert len(visible.encode("utf-16-le")) // 2 <= 4096
            for tag in ("code", "a", "b"):
                assert len(re.findall(rf"<{tag}[ >]", part)) == part.count(f"</{tag}>")
        assert "\n".join(parts) == "\n".join(lines)


def test_callback_data_is_short_and_checked():
    data = messages.callback_data("unwatch", 9999999999, "ro", messages.stamp(make()))
    assert len(data.encode()) < 64

    assert messages.parse_callback("pdf:14399840:en") == ("pdf", 14399840, "en", 0)
    assert messages.parse_callback("lang:0:ro") == ("lang", 0, "ro", 0)
    assert messages.parse_callback("watch:14399840:en:1765000000000001") == ("watch", 14399840, "en", 1765000000000001)
    for bad in (
        None,
        "",
        "pdf:14399840",
        "pdf:14399841:en",
        "pdf:0:en",
        "drop:14399840:en",
        "pdf:14399840:de",
        "pdf:14399840:en:1",
        "watch:14399840:en",
        "watch:14399840:en:x",
        "pdf:RO14399840:en",
        "pdf: 14399840:en",
    ):
        assert messages.parse_callback(bad) is None, bad


def test_a_case_without_a_category_leaves_it_out():
    change = Change("new_case", ("1/1/2026", "TribunalulCLUJ", None, "2026-12-01"))

    text = shown(messages.change_lines(make(), [change], "en"))

    assert "None" not in text and "1/1/2026 ·" in text and "· 1 December 2026" in text


def test_a_line_longer_than_a_message_is_cut_without_breaking_it():
    change = Change("name", ("😀" * 3000, "www.evil.com " * 300))

    parts = messages.split(messages.change_lines(make(), [change], "en"))

    for part in parts:
        visible = html.unescape(re.sub(r"<[^>]+>", "", part))
        assert len(visible.encode("utf-16-le")) // 2 <= 4096
        assert part.count("<code>") == part.count("</code>")
    # What lost its `code` is still no link.
    assert not re.search(r"\.com", re.sub(r"<code>.*?</code>", "", "".join(parts)))


@pytest.mark.parametrize(("asked", "limit", "waits"), [(60, 60, True), (61, 60, False), (300, 300, True)])
async def test_a_wait_that_is_too_long_is_not_waited(monkeypatch, asked, limit, waits):
    waited, calls = [], []

    async def sleep(seconds):
        waited.append(seconds)

    async def call():
        calls.append(True)
        if len(calls) == 1:
            raise TelegramRetryAfter(SendMessage(chat_id=1, text="x"), "Too Many Requests", asked)

    monkeypatch.setattr(messages.asyncio, "sleep", sleep)

    if waits:
        await messages.retrying(call, max_wait=limit)
    else:
        with pytest.raises(TelegramRetryAfter):
            await messages.retrying(call, max_wait=limit)
    assert waited == ([asked] if waits else [])


def test_a_court_is_named_as_people_write_it():
    change = Change("new_case", ("1/1/2026", "JudecatoriaSECTORUL1BUCURESTI", "Civil", "2026-12-01"))

    assert "Judecătoria Sectorul 1 București" in shown(messages.change_lines(make(), [change], "en"))


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_found_companies_with_hostile_names(lang):
    name = "\x1b\u202e" + HOSTILE + "X" * 200
    matches = [Match(CUI, name, "J2000000001401", struck_off, same=False) for struck_off in (False, True)]
    found = Found(date(2026, 12, 3), matches, more=True)

    lines = messages.found_lines(found, lang)

    outside = outside_code(lines)
    assert "evil" not in outside and "someone" not in outside and "2000000001401" not in outside
    assert "<a" not in "\n".join(lines) and "\x1b" not in "\n".join(lines) and "\u202e" not in "\n".join(lines)
    assert TEXTS[lang]["find.struck_off"] in lines[-3] and TEXTS[lang]["find.struck_off"] not in lines[-4]
    for (button,), match in zip(messages.found_keyboard(found, lang).inline_keyboard, matches, strict=True):
        assert messages.parse_callback(button.callback_data) == ("check", CUI, lang, 0)
        assert len(button.text) <= 100 and "\x1b" not in button.text and "\u202e" not in button.text
        assert str(CUI) in button.text and match.reg_no in button.text


def test_ten_long_names_fit_in_one_message():
    matches = [Match(CUI, "Ș" * 200, "J2000000001401", True, same=False)] * 10

    assert len(messages.split(messages.found_lines(Found(date(2026, 12, 3), matches, more=True), "ro"))) == 1
