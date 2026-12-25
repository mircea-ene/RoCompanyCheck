import html
import re
from datetime import UTC, date, datetime

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from facts import HEALTHY_YEAR, NOT_OLD, OLD, OLD_NOTE, TODAY, company, courts, financials, own_case, registry
from fakes import CUI

from company_check import messages
from company_check.find import Found, Match
from company_check.models import Company, Report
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


def test_callback_data_is_short_and_checked():
    for section in ("brief", *messages.SECTIONS):
        for watched in (True, False):
            keyboard = messages.report_keyboard(9999999999, "ro", watched, 10**17 - 1, section)
            assert all(len(b.callback_data.encode()) <= 64 for row in keyboard.inline_keyboard for b in row)

    parse = messages.parse_callback
    assert parse("pdf:14399840:en") == ("pdf", 14399840, "en", 0, "")
    assert parse("pick:14399840:en") == ("pick", 14399840, "en", 0, "")
    assert parse("list:14399840:en") == ("list", 14399840, "en", 0, "")
    assert parse("lang:0:ro") == ("lang", 0, "ro", 0, "")
    assert parse("open:14399840:en:courts") == ("open", 14399840, "en", 0, "courts")
    assert parse("open:14399840:en:brief") == ("open", 14399840, "en", 0, "brief")
    # Under an alert, and in earlier messages, it does not say what the message shows.
    assert parse("watch:14399840:en:1765000000000001") == ("watch", 14399840, "en", 1765000000000001, "")
    assert parse("unwatch:14399840:en:17:people") == ("unwatch", 14399840, "en", 17, "people")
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
        "open:14399840:en",
        "open:14399840:en:",
        "open:14399840:en:all",
        "open:14399840:en:17:courts",
        "open:14399841:en:courts",
        "pdf:14399840:en:courts",
        "watch:14399840:en:courts",
        "watch:14399840:en:17:all",
        "watch:14399840:en:17:courts:courts",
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

    lines = messages.found_lines(found, lang, TODAY)

    outside = outside_code(lines)
    assert "evil" not in outside and "someone" not in outside and "2000000001401" not in outside
    assert "<a" not in "\n".join(lines) and "\x1b" not in "\n".join(lines) and "\u202e" not in "\n".join(lines)
    assert TEXTS[lang]["find.struck_off"] in lines[-3] and TEXTS[lang]["find.struck_off"] not in lines[-4]
    for (button,), match in zip(messages.found_keyboard(found, lang).inline_keyboard, matches, strict=True):
        assert messages.parse_callback(button.callback_data)[:3] == ("pick", CUI, lang)
        assert len(button.text) <= 100 and "\x1b" not in button.text and "\u202e" not in button.text
        assert str(CUI) in button.text and match.reg_no in button.text


def test_the_county_comes_first_where_a_phone_does_not_cut_it():
    matches = [
        Match(CUI, "ZARVON SRL", "J2025000001001", False, same=True, county="TL"),
        Match(CUI, "ZARVON SRL", "J36/1/1997", True, same=True, county="CJ"),
        Match(CUI, "ZARVON SRL", "J36/1/1997", False, same=True),
    ]
    found = Found(date(2026, 12, 3), matches, more=False)

    text = shown(messages.found_lines(found, "en", TODAY))
    buttons = [row[0].text for row in messages.found_keyboard(found, "en").inline_keyboard]

    assert f"1. ZARVON SRL\nTL · CUI {CUI} · J2025000001001\n" in text
    assert f"3. ZARVON SRL\nCUI {CUI} · J36/1/1997\n" in text
    assert buttons[0].startswith("TL · ZARVON SRL · ") and buttons[1].startswith("struck off · CJ · ZARVON SRL · ")
    assert buttons[2].startswith("ZARVON SRL · ")


def test_ten_long_names_fit_in_one_message():
    matches = [Match(CUI, "Ș" * 200, "J2000000001401", True, same=False)] * 10

    assert len(messages.split(messages.found_lines(Found(date(2026, 12, 3), matches, more=True), "ro", TODAY))) == 1


@pytest.mark.parametrize("lang", ["ro", "en"])
@pytest.mark.parametrize("matches", [[], [Match(CUI, "ZARVON SRL", "J40/1/1997", struck_off=False, same=True)]])
def test_a_search_says_that_the_registry_data_is_old(matches, lang):
    old, newer = (messages.found_lines(Found(day, matches, more=False), lang, TODAY) for day in (OLD, NOT_OLD))

    assert old[-1] == f"⚠️ {OLD_NOTE[lang]}"
    assert "⚠️" not in str(newer)


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_buttons_under_a_report(lang):
    texts = TEXTS[lang]

    def labels(**options):
        return [
            [b.text for b in row] for row in messages.report_keyboard(CUI, lang, stamp=1, **options).inline_keyboard
        ]

    risk, finances, tax, courts_, suing, contracts, people, sources = (
        texts[f"button.{section}"] for section in messages.SECTIONS
    )
    assert labels(watched=False) == [
        [risk, finances],
        [tax, courts_],
        [suing, contracts],
        [people, sources],
        [texts["button.compare"]],
        [texts["button.pdf"], texts["button.watch"]],
    ]
    assert labels(watched=True, opened="courts") == [
        [risk, finances],
        [tax, f"▾ {courts_}"],
        [suing, contracts],
        [people, sources],
        [texts["button.back"]],
        [texts["button.compare"]],
        [texts["button.pdf"], texts["button.unwatch"]],
    ]
    assert labels(watched=False, chosen=True)[-3:] == [
        [texts["button.list"]],
        [texts["button.compare"]],
        [texts["button.pdf"], texts["button.watch"]],
    ]


def test_a_notice_has_its_first_sentence_in_bold():
    assert messages.notice("It failed. Try <later>. Or not.") == "⚠️ <b>It failed.</b>\nTry &lt;later&gt;. Or not."
    assert messages.notice("One sentence only.", "ℹ️") == "ℹ️ One sentence only."


def test_an_alert_names_the_company_and_leaves_a_line_between_its_parts():
    change = Change("new_case", ("1/1/2026", "TribunalulCLUJ", "Civil", "2026-12-01"))

    text = shown(messages.change_lines(make(lang="ro"), [change, Change("vat", (False,))], "ro"))

    assert text == (
        "🔔 Schimbări de la ultima verificare\n\n"
        "🏢 EXEMPLU SRL\nCUI 14399840 · J40/1/1997\n\n"
        "• Dosar nou în instanță: 1/1/2026 · Tribunalul Cluj · Civil · 01.12.2026\n"
        "• Compania nu mai este înregistrată în scopuri de TVA.\n\n"
        "Identificate după nume.\n\n"
        "Verificat la 23.12.2026 · Doar cu scop informativ. Bazat pe date publice; verificați înainte de a decide."
    )


def test_callback_data_stays_within_64_bytes():
    for number in range(2, 10):
        section = f"finances{number}"
        keyboard = messages.report_keyboard(9999999999, "ro", False, 10**17 - 1, section)
        assert all(len(b.callback_data.encode()) <= 64 for row in keyboard.inline_keyboard for b in row)
        assert messages.parse_callback(f"open:14399840:en:{section}") == ("open", 14399840, "en", 0, section)
        assert messages.parse_callback(f"watch:14399840:en:17:{section}") == ("watch", 14399840, "en", 17, section)
        assert keyboard.inline_keyboard[0][1].text == f"▾ {TEXTS['ro']['button.finances']}"
    for bad in ("finances1", "finances10", "tax2"):
        assert messages.parse_callback(f"open:14399840:en:{bad}") is None, bad
