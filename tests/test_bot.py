import asyncio
import logging
import os
import re
import signal
import threading
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from itertools import count

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramConflictError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageReplyMarkup,
    EditMessageText,
    GetUpdates,
    SendDocument,
    SendMessage,
    SendRichMessage,
    SetMyCommands,
)
from aiogram.types import Update
from facts import HEALTHY_YEAR, SUING, SUING_PERSON, courts, detailed_courts, financials, sanctions, tenders
from fakes import CUI, RISE, fake_bot, settings

from company_check import bot as app
from company_check import db, messages
from company_check import report as report_module
from company_check.models import Older, Refusal, SourceResult
from company_check.names import search_name
from company_check.texts import TEXTS

USER, OTHER, STRANGER = 111, 222, 999
# Eleven numbers with a right check digit.
CUIS = [19, 27, 35, 43, 51, 60, 78, 86, 94, 108, 116]
_ids = count(1)


def user(user_id, language="en"):
    return {
        "id": user_id,
        "is_bot": False,
        "first_name": "Secretname",
        "username": "secretuser",
        "language_code": language,
    }


def message_dict(user_id, text, language="en", chat_type="private"):
    chat_id = user_id if chat_type == "private" else -100
    return {
        "message_id": next(_ids),
        "date": int(datetime.now(UTC).timestamp()),
        "chat": {"id": chat_id, "type": chat_type},
        "from": user(user_id, language),
        "text": text,
        "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        if text.startswith("/")
        else [],
    }


def message(user_id, text, language="en", chat_type="private", kind="message"):
    return Update.model_validate({"update_id": next(_ids), kind: message_dict(user_id, text, language, chat_type)})


def tap(user_id, data, language="en", keyboard=None, chat_type="private", message_id=None):
    shown = message_dict(user_id, "shown", chat_type=chat_type)
    shown["message_id"] = message_id or shown["message_id"]
    if keyboard:
        shown["reply_markup"] = keyboard.model_dump(exclude_none=True)
    query = {
        "id": str(next(_ids)),
        "from": user(user_id, language),
        "chat_instance": "1",
        "data": data,
        "message": shown,
    }
    return Update.model_validate({"update_id": next(_ids), "callback_query": query})


_SHOWING = (SendMessage, SendRichMessage, EditMessageText)


def text_of(request) -> str:
    """What a request puts into the chat, whether as text or as a rich message."""
    rich = getattr(request, "rich_message", None)
    return rich.html if rich else request.text


class Chat:
    """The bot, fed with updates."""

    def __init__(self, deps):
        self.deps = replace(deps, settings=settings(allowed_user_ids=[USER, OTHER]))
        self.dispatcher = app.create_dispatcher(self.deps)
        self.bot = fake_bot()

    @property
    def session(self):
        return self.bot.session

    async def feed(self, update):
        self.session.requests.clear()
        await self.dispatcher.feed_update(self.bot, update)
        return self.session.requests

    async def say(self, text, user_id=USER, **options):
        return await self.feed(message(user_id, text, **options))

    async def tap(self, data, user_id=USER, **options):
        return await self.feed(tap(user_id, data, **options))

    def texts(self) -> list[str]:
        return [text_of(r) for r in self.session.requests if isinstance(r, _SHOWING)]

    def buttons(self) -> list[str]:
        return [
            button.callback_data
            for request in self.session.requests
            if (markup := getattr(request, "reply_markup", None))
            for row in markup.inline_keyboard
            for button in row
        ]

    async def stored(self) -> int:
        tables = ("user_lang", "watch", "daily_checks", "report_cache")
        return sum([await self.deps.pool.fetchval(f"SELECT count(*) FROM {table}") for table in tables])


@pytest.fixture
def chat(deps, claude, monkeypatch):
    claude.answers = [[RISE] for _ in range(20)]
    # The registry updates would leave the test database, and the machine.
    monkeypatch.setattr(app, "update_forever", lambda deps: asyncio.Event().wait())
    return Chat(deps)


async def until(done):
    """Wait for something that another task will do."""
    async with asyncio.timeout(5):
        while not done():  # noqa: ASYNC110 - there is no event to wait for
            await asyncio.sleep(0.01)


def said(key: str, lang="en", icon="⚠️") -> str:
    """One of the bot's plain texts, as a message."""
    return messages.notice(TEXTS[lang][key], icon)


def still(text: str, lang="en") -> str:
    """A reply that names no company, while the other one is waited for."""
    return f"{text}\n\n{TEXTS[lang]['bot.compare_still']}"


def stamped(chat, action) -> str:
    """The data of the button under the last brief."""
    return next(data for data in reversed(chat.buttons()) if data.startswith(f"{action}:"))


def assert_no_previews(requests):
    for request in requests:
        if isinstance(request, (SendMessage, EditMessageText)) and request.text:
            assert request.link_preview_options.is_disabled, request
            assert request.parse_mode == "HTML", request


# --- Who may use the bot ---

_ATTEMPTS = ["/start", f"/check {CUI}", "/watches", str(CUI), "secret words"]
_BUTTONS = [f"{a}:{CUI}:en" for a in ("check", "pdf", "src", "remove", "report")] + [
    f"watch:{CUI}:en:1",
    f"unwatch:{CUI}:en:1",
    f"open:{CUI}:en:suing",
    "lang:0:ro",
    "junk",
]


@pytest.mark.parametrize("text", _ATTEMPTS)
async def test_a_stranger_is_refused_every_message(chat, sources, claude, text, caplog):
    caplog.set_level(logging.DEBUG)
    for kind in ("message", "edited_message"):
        (reply,) = await chat.say(text, user_id=STRANGER, kind=kind)

        assert isinstance(reply, SendMessage) and reply.chat_id == STRANGER
        assert f"<code>{STRANGER}</code>" in reply.text
        assert "Private bot" in reply.text and "Bot privat" in reply.text
        assert reply.link_preview_options.is_disabled
    assert not sources.calls and not claude.requests
    assert await chat.stored() == 0
    for private in ("secretuser", "Secretname", "secret words"):
        assert private not in caplog.text


@pytest.mark.parametrize("data", _BUTTONS)
async def test_a_stranger_is_refused_every_button(chat, sources, data):
    (reply,) = await chat.tap(data, user_id=STRANGER)

    assert isinstance(reply, AnswerCallbackQuery) and reply.show_alert
    assert str(STRANGER) in reply.text and len(reply.text) <= 200
    assert not sources.calls
    assert await chat.stored() == 0


async def test_an_empty_list_lets_nobody_in(chat):
    chat.dispatcher = app.create_dispatcher(replace(chat.deps, settings=settings()))

    (reply,) = await chat.say("/start")

    assert str(USER) in reply.text


async def test_a_refusal_that_cannot_be_sent_is_not_logged_with_the_id(chat, caplog):
    chat.session.fail = lambda method: TelegramBadRequest(method, f"chat {STRANGER} not found")

    await chat.say("/start", user_id=STRANGER)

    assert str(STRANGER) not in caplog.text


@pytest.mark.parametrize("chat_type", ["group", "supergroup", "channel"])
async def test_groups_and_channels_are_ignored(chat, sources, chat_type):
    for user_id in (USER, STRANGER):
        assert await chat.say(f"/check {CUI}", user_id=user_id, chat_type=chat_type) == []
        assert await chat.tap(f"check:{CUI}:en", user_id=user_id, chat_type=chat_type) == []
    assert not sources.calls


async def test_other_updates_reach_no_handler(chat):
    member = {"status": "member", "user": user(STRANGER)}
    updates = [
        {"inline_query": {"id": "1", "from": user(STRANGER), "query": "x", "offset": ""}},
        {
            "my_chat_member": {
                "chat": {"id": STRANGER, "type": "private"},
                "from": user(STRANGER),
                "date": 0,
                "old_chat_member": member,
                "new_chat_member": member,
            }
        },
        {"channel_post": message_dict(STRANGER, "/start", chat_type="channel")},
    ]
    for update in updates:
        assert await chat.feed(Update.model_validate({"update_id": next(_ids)} | update)) == []


async def test_logs_hold_no_message_text_or_names(chat, caplog):
    caplog.set_level(logging.INFO)

    await chat.say("/secret words")
    await chat.say("secret words")
    await chat.say(f"/check {CUI}")

    for private in ("secretuser", "Secretname", "secret words", "EXEMPLU"):
        assert private not in caplog.text


async def test_an_error_is_logged_by_its_kind_only(chat, caplog, monkeypatch):
    async def fetch(pool, user_id):
        raise OSError("secret words")

    monkeypatch.setattr(db, "fetch_watches", fetch)

    await chat.say("/watches")

    assert "OSError" in caplog.text and "secret words" not in caplog.text


# --- Conversation ---


@pytest.mark.parametrize(("language", "lang", "other"), [("ro", "ro", "en"), ("en-GB", "en", "ro"), ("de", "en", "ro")])
async def test_start_offers_a_sample_and_the_other_language(chat, language, lang, other):
    (reply,) = await chat.say("/start", language=language)

    assert reply.text == TEXTS[lang]["bot.start"]
    assert chat.buttons() == [f"check:14399840:{lang}", f"lang:0:{other}"]
    assert_no_previews(chat.session.requests)


async def test_a_chosen_language_is_kept(chat):
    await chat.tap("lang:0:ro")

    assert chat.texts() == [TEXTS["ro"]["bot.start"]]
    await chat.say("/start", language="en")
    assert chat.texts() == [TEXTS["ro"]["bot.start"]]


@pytest.mark.parametrize(
    "text",
    [
        f"/check {CUI}",
        f"/check RO {CUI}",
        f"/check CUI: RO{CUI}",
        str(CUI),
        f"ro{CUI}",
        " RO 1439 9840 ",
        f"CUI {CUI}",
        f"RO-{CUI}",
        "14.399.840",
        f"{CUI}.",
        f"\u200e{CUI}",
    ],
)
async def test_a_check_shows_progress_then_the_brief(chat, text):
    await chat.say(text)

    progress, *edits = chat.session.requests
    assert isinstance(progress, SendMessage) and "two minutes" in progress.text
    assert all(isinstance(edit, EditMessageText) for edit in edits)
    assert len(edits) == 10  # one for each source, then the brief
    assert "ANAF company status: checked" in edits[0].text
    assert "EXEMPLU SRL" in edits[-1].text and TEXTS["en"]["report.disclaimer"] in edits[-1].text
    assert edits[-1].reply_markup
    *others, watch_button = chat.buttons()
    assert others == [
        # Nothing was found at the courts. The representatives are not imported, which their section says.
        *(f"open:{CUI}:en:{section}" for section in ("risk", "finances", "tax", "people", "sources")),
        f"compare:{CUI}:en",
        f"pdf:{CUI}:en",
    ]
    assert re.fullmatch(rf"watch:{CUI}:en:\d+:brief", watch_button)
    assert_no_previews(chat.session.requests)


async def test_a_source_that_was_checked_only_in_part_says_so_while_the_check_runs(chat, sources):
    sources.results["tenders"] = tenders(partial=True, more=True, unmatched=1)

    await chat.say(str(CUI))

    assert "EU tenders in TED: checked only in part" in chat.session.requests[-2].text
    assert "EU tenders in TED: no data found" not in chat.session.requests[-2].text


async def test_a_recent_report_is_shown_at_once(chat, sources):
    await chat.say(str(CUI))
    sources.calls.clear()

    await chat.say(str(CUI))

    assert [type(r) for r in chat.session.requests] == [SendMessage, EditMessageText]
    assert not sources.calls


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("14399841", "cui.check_digit"),
        ("/check 14399841", "cui.check_digit"),
        ("123456789012", "cui.format"),
        ("/check 123 456 789 012", "cui.format"),
        ("1439984O", "cui.format"),
        ("/check 1439984O", "cui.format"),
        ("CUI: 14399841", "cui.check_digit"),
        ("/check ab", "find.length"),
        ("S.C. AB S.R.L.", "find.length"),
        ("a" * 201, "find.length"),
        ("/check", "bot.check_usage"),
        ("/nothing", "bot.hint"),
    ],
)
async def test_what_is_not_a_cui_is_explained(chat, sources, text, key):
    await chat.say(text)

    icon = "⚠️" if key.startswith("cui.") else "ℹ️"
    assert chat.texts() == [said(key, icon=icon)]
    assert not sources.calls


async def test_a_refused_company(chat, sources):
    sources.results["anaf_company"] = SourceResult(source="anaf_company", status="not_found", facts=[])

    await chat.say(str(CUI))

    assert chat.texts()[-1] == said("refusal.not_found")


async def test_a_check_that_breaks_says_so(chat, monkeypatch, caplog):
    async def build_report(*args, **kwargs):
        raise OSError("secret words")

    monkeypatch.setattr(app, "build_report", build_report)

    await chat.say(str(CUI))
    await chat.say(str(CUI))

    assert chat.texts()[-1] == said("bot.failed")
    assert "secret words" not in caplog.text


async def test_one_check_at_a_time_for_each_user(chat, sources):
    release = asyncio.Event()
    sources.behaviour["courts"] = release.wait
    first = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, str(CUI))))
    try:
        # A user who is not turned away waits for the first check, and this one for `release`.
        async with asyncio.timeout(5):
            # The eight other sources each show their progress, which must not come later, among the answers below.
            await until(lambda: len(chat.texts()) == 9)

            await chat.say(str(CUI))
            assert chat.texts() == [said("bot.busy", icon="⏳")]

            # Another user is served while this check waits.
            await chat.say("/start", user_id=OTHER)
            assert chat.texts() == [TEXTS["en"]["bot.start"]]
    finally:
        release.set()
    await first
    await chat.say(str(CUI))
    assert said("bot.busy", icon="⏳") not in chat.texts()


async def test_a_cancelled_check_says_it_was_interrupted(chat, sources):
    sources.behaviour["courts"] = asyncio.Event().wait
    check = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, str(CUI))))
    await until(lambda: "courts" in sources.called())

    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check

    assert chat.texts()[-1] == said("bot.interrupted")


@pytest.mark.parametrize("error", ["flood", "not modified"])
async def test_a_progress_edit_that_fails_does_not_fail_the_check(chat, error):
    def fail(method):
        if isinstance(method, EditMessageText) and "EXEMPLU" not in method.text:
            if error == "flood":
                return TelegramRetryAfter(method, "Too Many Requests", 60)
            return TelegramBadRequest(method, "Bad Request: message is not modified")

    chat.session.fail = fail

    await asyncio.wait_for(chat.say(str(CUI)), 10)

    assert "EXEMPLU SRL" in chat.texts()[-1]
    if error == "flood":
        # After being told to wait, progress is left alone.
        assert len(chat.session.of(EditMessageText)) == 2


@pytest.mark.parametrize(
    ("failures", "kinds"), [(1, [EditMessageText] * 2), (2, [EditMessageText] * 2 + [SendMessage])]
)
async def test_a_network_error_on_the_brief_is_retried_then_it_is_sent_anew(chat, failures, kinds):
    left = [TelegramNetworkError] * failures

    def fail(method):
        if isinstance(method, EditMessageText) and "EXEMPLU" in method.text and left:
            return left.pop()(method, "timeout")

    chat.session.fail = fail

    await chat.say(str(CUI))

    assert [type(r) for r in chat.session.requests if "EXEMPLU" in getattr(r, "text", "")] == kinds


@pytest.mark.parametrize("error", ["flood", "not modified", "gone"])
async def test_the_brief_arrives_when_its_edit_fails(chat, monkeypatch, error):
    waited = []

    async def sleep(seconds):
        waited.append(seconds)

    monkeypatch.setattr(messages.asyncio, "sleep", sleep)
    failures = []

    def fail(method):
        if isinstance(method, EditMessageText) and "EXEMPLU" in method.text and not failures:
            failures.append(method)
            if error == "flood":
                return TelegramRetryAfter(method, "Too Many Requests", 3)
            if error == "not modified":
                return TelegramBadRequest(method, "Bad Request: message is not modified")
            return TelegramBadRequest(method, "Bad Request: message to edit not found")

    chat.session.fail = fail

    await chat.say(str(CUI))

    briefs = [r for r in chat.session.requests if "EXEMPLU" in getattr(r, "text", "")]
    expected = {
        "flood": [EditMessageText] * 2,
        "not modified": [EditMessageText],
        "gone": [EditMessageText, SendMessage],
    }
    assert [type(r) for r in briefs] == expected[error]
    assert waited == ([3] if error == "flood" else [])
    assert said("bot.failed") not in chat.texts()


async def test_a_message_without_text_gets_the_hint(chat):
    update = message(USER, "x").model_dump(exclude_none=True, by_alias=True)
    del update["message"]["text"]

    await chat.feed(Update.model_validate(update))

    assert chat.texts() == [said("bot.hint", icon="ℹ️")]


# --- Finding a company by name ---


async def add_company(chat, cui, name, struck_off=False):
    pool = chat.deps.pool
    await pool.execute("DELETE FROM onrc_import")
    await pool.execute("INSERT INTO onrc_import VALUES ('2026-12-03', 'https://data.gov.ro/x', now())")
    await pool.execute("INSERT INTO onrc_name VALUES ($1, $2, $3, $4)", cui, name, f" {search_name(name)} ", struck_off)
    await pool.execute("INSERT INTO onrc_company VALUES ($1, $2, 1048)", cui, f"J40/{cui}/2000")


@pytest.mark.parametrize(
    "text", ["zarvon", "/check S.C. Zarvon S.R.L.", "ZÂRVON", "Zarvon societate cu raspundere limitata"]
)
async def test_one_company_with_the_name_is_checked_at_once(chat, sources, text):
    await add_company(chat, CUI, "ZARVON SRL")

    await chat.say(text)

    assert ("anaf_company", CUI) in sources.calls
    assert "EXEMPLU SRL" in chat.texts()[-1]


async def test_one_similar_company_is_confirmed_with_a_tap(chat, sources):
    await add_company(chat, CUI, "ZARVON TRANS SRL")

    await chat.say("zarvon")

    (text,) = chat.texts()
    assert said("find.one", icon="🔎") in text and "ZARVON TRANS SRL" in text and "3 December 2026" in text
    assert "ONRC" in text and "CC BY 4.0" in text
    assert chat.buttons() == [f"pick:{CUI}:en"]
    assert not sources.calls and await chat.stored() == 0

    # Also after a restart.
    chat.dispatcher = app.create_dispatcher(chat.deps)
    await chat.tap(f"pick:{CUI}:en")

    assert "EXEMPLU SRL" in chat.texts()[-1]
    assert await chat.deps.pool.fetchval("SELECT used FROM daily_checks") == 1


async def test_another_legal_form_than_typed_is_confirmed_with_a_tap(chat, sources):
    await add_company(chat, CUI, "ZARVON SRL")

    await chat.say("Zarvon S.A.")

    assert "ZARVON SRL" in chat.texts()[0]
    assert chat.buttons() == [f"pick:{CUI}:en"]
    assert not sources.calls


async def test_two_companies_are_a_choice_even_if_one_has_the_very_name(chat, sources):
    await add_company(chat, CUI, "ZARVON SRL")
    await add_company(chat, 1590082, "ZARVON TRANS SRL", struck_off=True)

    (reply,) = await chat.say("zarvon", language="ro")

    assert said("find.choose", "ro", icon="🔎") in reply.text and TEXTS["ro"]["find.more"] not in reply.text
    labels = [row[0].text for row in reply.reply_markup.inline_keyboard]
    assert labels == [
        f"ZARVON SRL · {CUI} · J40/{CUI}/2000",
        "radiată · ZARVON TRANS SRL · 1590082 · J40/1590082/2000",
    ]
    assert chat.buttons() == [f"pick:{CUI}:ro", "pick:1590082:ro"]
    assert not sources.calls


async def test_more_than_ten_companies(chat):
    for index, cui in enumerate(CUIS):
        await add_company(chat, cui, f"ZARVON {chr(65 + index) * 5} SRL")

    await chat.say("zarvon")

    assert TEXTS["en"]["find.more"] in chat.texts()[0]
    assert len(chat.buttons()) == 10


async def test_no_company_with_the_name(chat, sources):
    await add_company(chat, CUI, "ZARVON SRL")

    await chat.say("mobila de lemn")

    (text,) = chat.texts()
    assert text.startswith("🔎 <b>No company with a name like this") and "of 3 December 2026.</b>\n" in text
    assert "sole traders" in text and "CUI" in text
    assert not chat.buttons() and not sources.calls


async def test_a_search_in_old_registry_data_says_so(chat, clock):
    await add_company(chat, CUI, "ZARVON SRL")
    clock.today = date(2027, 2, 2)

    await chat.say("mobila de lemn")

    assert "more than 60 days old, of 3 December 2026" in chat.texts()[0]


async def test_names_must_be_imported_first(chat, sources):
    await chat.say("zarvon")

    assert chat.texts() == [said("find.not_imported")]
    await chat.say(str(CUI))
    assert "EXEMPLU SRL" in chat.texts()[-1]


async def test_a_search_that_fails_says_so_and_logs_only_the_kind(chat, monkeypatch, caplog):
    async def fail(pool, text):
        raise OSError(f"about {text}")

    monkeypatch.setattr(app, "find_companies", fail)

    await chat.say("secret words")

    assert chat.texts() == [said("bot.action_failed")]
    assert "OSError" in caplog.text and "secret words" not in caplog.text


async def test_the_text_searched_for_is_not_logged(chat, caplog):
    caplog.set_level(logging.DEBUG)
    await add_company(chat, CUI, "ZARVON TRANS SRL")

    await chat.say("zarvon")
    await chat.say("secret words")

    assert not re.search("zarvon|secret", caplog.text, re.IGNORECASE)


# --- Choosing from a list ---

LISTED = 66


def same_buttons(request, other) -> bool:
    # Not the objects: aiogram also compares which bot they belong to.
    return request.reply_markup.model_dump() == other.reply_markup.model_dump()


async def listed(chat):
    """Search for a name that two companies have, and return the message with the list."""
    await add_company(chat, CUI, "ZARVON SRL")
    await add_company(chat, 1590082, "ZARVON TRANS SRL")
    (reply,) = await chat.say("zarvon")
    return reply


async def pick(chat, reply, cui=CUI, message_id=LISTED):
    return await chat.tap(f"pick:{cui}:en", keyboard=reply.reply_markup, message_id=message_id)


async def test_the_report_takes_the_place_of_the_list_and_a_button_brings_it_back(chat, sources):
    reply = await listed(chat)

    # Also if the bot was restarted since the search.
    chat.dispatcher = app.create_dispatcher(chat.deps)
    await pick(chat, reply)

    assert not chat.session.of(SendMessage)
    assert {edit.message_id for edit in chat.session.of(EditMessageText)} == {LISTED}
    assert state(chat) == ("brief", "brief") and f"list:{CUI}:en" in chat.buttons()

    # The button stays while sections open and the company is watched.
    await chat.tap(f"open:{CUI}:en:finances", message_id=LISTED)
    assert state(chat) == ("finances", "finances") and f"list:{CUI}:en" in chat.buttons()
    await chat.tap(stamped(chat, "watch"), message_id=LISTED)
    assert f"list:{CUI}:en" in chat.buttons()

    await chat.tap(f"list:{CUI}:en", message_id=LISTED)
    (edit,) = chat.session.of(EditMessageText)
    # The fake message says "shown" where the real one has the text of the list.
    assert (edit.message_id, edit.text) == (LISTED, "shown") and same_buttons(edit, reply)
    assert not chat.session.of(SendMessage)

    # Another company from the same list.
    sources.calls.clear()
    await pick(chat, reply, 1590082)
    assert ("anaf_company", 1590082) in sources.calls and "list:1590082:en" in chat.buttons()


async def test_a_list_that_cannot_be_changed_stays_and_the_report_is_sent(chat):
    reply = await listed(chat)
    chat.session.fail = lambda method: (
        TelegramBadRequest(method, "Bad Request: message can't be edited")
        if isinstance(method, EditMessageText) and method.message_id == LISTED
        else None
    )

    await pick(chat, reply)

    assert len(chat.session.of(SendMessage)) == 1 and state(chat) == ("brief", "brief")


async def test_a_check_without_a_report_keeps_the_choices(chat, monkeypatch):
    reply = await listed(chat)

    async def build_report(*args, **kwargs):
        raise OSError

    with monkeypatch.context() as broken_check:
        broken_check.setattr(app, "build_report", build_report)
        await pick(chat, reply)
    assert chat.texts()[-1] == said("bot.failed")
    assert same_buttons(chat.session.requests[-1], reply)

    await pick(chat, reply)
    assert state(chat) == ("brief", "brief")
    # The list is the first one, not the message about the failure.
    await chat.tap(f"list:{CUI}:en", message_id=LISTED)
    assert chat.texts() == ["shown"]


async def test_a_list_that_is_lost_is_said(chat):
    await pick(chat, await listed(chat))
    chat.dispatcher = app.create_dispatcher(chat.deps)

    await chat.tap(f"list:{CUI}:en", message_id=LISTED)

    assert chat.texts() == [said("bot.list_gone", icon="ℹ️")]


async def test_a_running_check_leaves_the_list_alone(chat, sources):
    reply = await listed(chat)
    release = asyncio.Event()
    sources.behaviour["courts"] = release.wait
    first = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, str(CUI))))
    await until(lambda: "courts" in sources.called())
    try:
        await pick(chat, reply, 1590082)
        assert said("bot.busy", icon="⏳") in chat.texts()
        assert LISTED not in {edit.message_id for edit in chat.session.of(EditMessageText)}
    finally:
        release.set()
    await first


async def test_a_late_refresh_does_not_cover_the_list(chat):
    """The watch button was tapped just before the list came back."""
    await pick(chat, await listed(chat))
    watch = stamped(chat, "watch")
    await chat.tap(f"list:{CUI}:en", message_id=LISTED)

    await chat.tap(watch, message_id=LISTED)

    assert not chat.session.of(EditMessageText)
    assert await db.is_watched(chat.deps.pool, USER, CUI)


async def test_a_company_that_was_not_picked_has_no_list(chat):
    await chat.say(str(CUI))
    assert not [data for data in chat.buttons() if data.startswith("list:")]


# --- Buttons ---


async def test_the_pdf_button(chat, monkeypatch):
    await chat.say(str(CUI))
    threads = []
    render = app.render_pdf

    def spy(report, lang):
        threads.append(threading.current_thread())
        return render(report, lang)

    monkeypatch.setattr(app, "render_pdf", spy)

    await chat.tap(f"pdf:{CUI}:en")

    (document,) = chat.session.of(SendDocument)
    assert document.document.filename == "14399840_2026-12-23.pdf"
    assert document.document.data.startswith(b"%PDF")
    assert threads and threads[0] is not threading.main_thread()
    assert chat.session.of(AnswerCallbackQuery)


@pytest.mark.parametrize(
    ("action", "title"),
    [("details", "📊 <b>Finanțe · 2024–2025</b>"), ("src", "🔗 <b>Surse</b>"), ("report", "📝 <b>Rezumat</b>")],
)
async def test_the_buttons_of_earlier_messages_and_of_alerts(chat, action, title):
    await chat.say(str(CUI), language="ro")

    # The language is the button's, whatever the user's is now.
    await chat.tap(f"{action}:{CUI}:ro")

    # The report opens in a new message, because the alert is to stay.
    (request,) = chat.session.of(SendMessage if action == "report" else EditMessageText)
    assert title in text_of(request) and len(chat.texts()) == 1
    assert_no_previews(chat.session.requests)


# --- Sections ---

SECTIONS = {
    "risk": "📉 <b>Risk</b>",
    "finances": "📊 <b>Finances · 2024–2025</b>",
    "tax": "🏛 <b>Tax status</b>",
    "courts": "⚖️ <b>Court cases</b>",
    "suing": "👤 <b>Who is suing the company</b>",
    "contracts": "🏗 <b>Public contracts</b>",
    "people": "👥 <b>Legal representatives</b>",
    "sources": "🔗 <b>Sources</b>",
}
SHOWN = 77


def state(chat) -> tuple[str, str]:
    """The section that the message shows, by its text, and the one its buttons mark as open."""
    request = [r for r in chat.session.requests if isinstance(r, _SHOWING)][-1]
    (text,) = [name for name, title in {"brief": "📝 <b>Summary</b>", **SECTIONS}.items() if title in text_of(request)]
    labels = {f"▾ {TEXTS['en'][f'button.{section}']}": section for section in SECTIONS}
    marked = [labels[b.text] for row in request.reply_markup.inline_keyboard for b in row if b.text in labels]
    return text, *(marked or ["brief"])


@pytest.mark.parametrize("section", SECTIONS)
async def test_a_section_opens_and_closes_in_the_same_message(chat, sources, caplog, section):
    caplog.set_level(logging.DEBUG)
    sources.results["courts"] = detailed_courts()
    await chat.say(str(CUI))
    assert SUING_PERSON not in chat.texts()[-1]
    sources.calls.clear()
    # Also after a restart.
    chat.dispatcher = app.create_dispatcher(chat.deps)

    await chat.tap(f"open:{CUI}:en:{section}", message_id=SHOWN)

    answer, edit = chat.session.requests
    assert isinstance(answer, AnswerCallbackQuery) and isinstance(edit, EditMessageText)
    assert edit.message_id == SHOWN and "🏢 <b>EXEMPLU SRL</b>" in text_of(edit)
    assert state(chat) == (section, section)
    assert (SUING_PERSON in text_of(edit)) == (section == "suing")
    # A tap on the open section closes it, and so does "Back".
    closing = f"open:{CUI}:en:brief"
    assert chat.buttons().count(closing) == 2 and f"open:{CUI}:en:{section}" not in chat.buttons()
    assert chat.buttons()[-2:] == [f"pdf:{CUI}:en", stamped(chat, "watch")]
    assert stamped(chat, "watch").endswith(f":{section}")
    assert_no_previews(chat.session.requests)

    await chat.tap(closing, message_id=SHOWN)

    assert state(chat) == ("brief", "brief") and len(chat.texts()) == 1
    assert chat.buttons().count(closing) == 0
    assert not sources.calls
    assert SUING not in caplog.text and SUING_PERSON not in caplog.text


async def test_a_section_that_is_already_open_is_no_error(chat):
    await chat.say(str(CUI))
    chat.session.fail = lambda method: (
        TelegramBadRequest(method, "Bad Request: message is not modified")
        if isinstance(method, EditMessageText)
        else None
    )

    requests = await chat.tap(f"open:{CUI}:en:finances")

    assert [type(r) for r in requests] == [AnswerCallbackQuery, EditMessageText]


@pytest.mark.parametrize("error", ["message to edit not found", "message can't be edited"])
async def test_a_message_that_cannot_be_edited_is_sent_anew(chat, error):
    await chat.say(str(CUI))
    chat.session.fail = lambda method: (
        TelegramBadRequest(method, f"Bad Request: {error}") if isinstance(method, EditMessageText) else None
    )

    await chat.tap(f"open:{CUI}:en:courts")

    assert len(chat.session.of(SendMessage)) == 1 and state(chat) == ("courts", "courts")
    # The next tap is under the new message.
    chat.session.fail = lambda method: None
    await chat.tap(f"open:{CUI}:en:sources")
    assert state(chat) == ("sources", "sources")


async def test_a_table_that_cannot_replace_the_message_is_sent_anew(chat):
    await chat.say(str(CUI))
    chat.session.fail = lambda method: (
        TelegramBadRequest(method, "Bad Request: message can't be edited")
        if isinstance(method, EditMessageText)
        else None
    )

    await chat.tap(f"open:{CUI}:en:finances")

    (sent,) = chat.session.of(SendRichMessage)
    assert "<table" in sent.rich_message.html and sent.rich_message.skip_entity_detection
    assert state(chat) == ("finances", "finances")


async def test_a_tap_without_its_message_is_answered_in_a_new_one(chat):
    await chat.say(str(CUI))
    update = tap(USER, f"open:{CUI}:en:people").model_dump(exclude_none=True, by_alias=True)
    del update["callback_query"]["message"]
    update["callback_query"]["inline_message_id"] = "1"

    await chat.feed(Update.model_validate(update))

    assert len(chat.session.of(SendMessage)) == 1 and state(chat) == ("people", "people")


async def test_a_newer_report_is_shown_with_its_date(chat, clock, sources):
    await chat.say(str(CUI))
    old = stamped(chat, "watch")
    clock.now += timedelta(days=2)
    sources.results["anaf_financials"] = financials({2025: HEALTHY_YEAR | {"net_revenue": 7_000}})
    await chat.say(str(CUI), user_id=OTHER)

    await chat.tap(f"open:{CUI}:en:finances", message_id=SHOWN)

    (text,) = chat.texts()
    assert "<b>7,000</b>" in text and "Checked on 25 December 2026" in text
    # The watch button is that of the report now shown.
    assert stamped(chat, "watch") != old.replace(":brief", ":finances")


async def test_quick_taps_leave_the_last_one(chat):
    """Edits that arrive in another order than the taps, or late, must not win over the last tap."""
    await chat.say(str(CUI))
    make_request = chat.session.make_request
    waiting = []

    async def slow(bot, method, timeout=None):  # noqa: ASYNC109 - aiogram's signature
        if isinstance(method, EditMessageText):
            waiting.append(method)
            # The first takes the longest.
            await asyncio.sleep(0.05 / len(waiting))
        return await make_request(bot, method, timeout)

    chat.session.make_request = slow
    chat.session.requests.clear()
    taps = ["finances", "courts", "brief", "suing"]

    await asyncio.gather(
        *(
            chat.dispatcher.feed_update(chat.bot, tap(USER, f"open:{CUI}:en:{section}", message_id=SHOWN))
            for section in taps
        )
    )

    assert state(chat) == ("suing", "suing")
    assert len(chat.session.of(AnswerCallbackQuery)) == len(taps)
    assert not chat.session.of(SendMessage)


async def test_the_order_of_taps_is_that_of_their_arrival(chat, monkeypatch):
    """Reading the user's language can take longer for the first tap than for the second."""
    await chat.say(str(CUI))
    fetch_lang, delays = db.fetch_lang, [0.05, 0]

    async def slow(pool, user_id):
        await asyncio.sleep(delays.pop(0))
        return await fetch_lang(pool, user_id)

    monkeypatch.setattr(db, "fetch_lang", slow)
    chat.session.requests.clear()

    await asyncio.gather(
        *(
            chat.dispatcher.feed_update(chat.bot, tap(USER, f"open:{CUI}:en:{section}", message_id=SHOWN))
            for section in ("finances", "courts")
        )
    )

    assert state(chat) == ("courts", "courts")


async def test_two_messages_open_their_sections_independently(chat):
    await chat.say(str(CUI))

    await chat.tap(f"open:{CUI}:en:finances", message_id=1)
    await chat.tap(f"open:{CUI}:en:courts", message_id=2)
    watch_data = stamped(chat, "watch").replace(":courts", ":finances")
    await chat.tap(watch_data, message_id=1)

    edit = chat.session.of(EditMessageText)[0]
    assert edit.message_id == 1 and SECTIONS["finances"] in text_of(edit)


@pytest.mark.parametrize("section", ["brief", "suing"])
async def test_watching_and_stopping_leave_the_section_open(chat, section):
    await chat.say(str(CUI))
    await chat.tap(f"open:{CUI}:en:{section}", message_id=SHOWN)

    for action, other in (("watch", "unwatch"), ("unwatch", "watch")):
        await chat.tap(stamped(chat, action), message_id=SHOWN)
        (edit,) = chat.session.of(EditMessageText)
        assert edit.reply_markup.inline_keyboard[-1][-1].callback_data.startswith(f"{other}:")
        assert f":{section}" in edit.reply_markup.inline_keyboard[-1][-1].callback_data
        chat.session.requests[:] = [edit]
        assert state(chat) == (section, section)


async def test_a_watch_tap_right_after_a_section_tap_keeps_the_section(chat):
    """The second tap comes from the buttons as they were before the first."""
    await chat.say(str(CUI))
    before = stamped(chat, "watch")
    chat.session.requests.clear()

    await asyncio.gather(
        *(
            chat.dispatcher.feed_update(chat.bot, tap(USER, data, message_id=SHOWN))
            for data in (f"open:{CUI}:en:people", before)
        )
    )

    edit = chat.session.of(EditMessageText)[-1]
    assert SECTIONS["people"] in edit.text
    assert edit.reply_markup.inline_keyboard[-1][-1].callback_data.startswith("unwatch:")
    assert edit.reply_markup.inline_keyboard[-1][-1].callback_data.endswith(":people")


@pytest.mark.parametrize("kind", ["watch", "unwatch"])
async def test_the_watch_button_of_an_alert_leaves_the_alert(chat, kind):
    await chat.say(str(CUI))
    stamp = stamped(chat, "watch").split(":")[3]
    if kind == "unwatch":
        await chat.tap(stamped(chat, "watch"))

    await chat.tap(f"{kind}:{CUI}:en:{stamp}")

    assert not chat.session.of(EditMessageText)
    (edit,) = chat.session.of(EditMessageReplyMarkup)
    other = "watch" if kind == "unwatch" else "unwatch"
    assert [b.callback_data for row in edit.reply_markup.inline_keyboard for b in row] == [
        f"report:{CUI}:en",
        f"pdf:{CUI}:en",
        f"{other}:{CUI}:en:{stamp}",
    ]


async def test_stopping_when_the_report_is_gone_still_changes_the_button(chat):
    await chat.say(str(CUI))
    await chat.tap(stamped(chat, "watch"))
    unwatch = stamped(chat, "unwatch")
    await chat.deps.pool.execute("DELETE FROM report_cache")

    await chat.tap(unwatch)

    (edit,) = chat.session.of(EditMessageReplyMarkup)
    assert edit.reply_markup.inline_keyboard[-1][-1].callback_data == unwatch.replace("unwatch", "watch")


async def test_the_messages_remembered_are_limited(chat, monkeypatch):
    monkeypatch.setattr(app, "_REMEMBERED_MESSAGES", 2)
    handlers = app._Handlers(chat.deps)
    monkeypatch.setattr(app, "_Handlers", lambda deps: handlers)
    chat.dispatcher = app.create_dispatcher(chat.deps)
    await chat.say(str(CUI))
    for number in range(5):
        await chat.tap(f"open:{CUI}:en:finances", message_id=number + 1)
        assert state(chat) == ("finances", "finances")
    assert [message_id for _, message_id in handlers.opened] == [4, 5]


@pytest.mark.parametrize("action", ["details", "pdf", "src", "watch", "report", "open"])
async def test_a_report_that_is_no_longer_stored(chat, sources, action):
    await chat.tap(f"{action}:{CUI}:en{ {'watch': ':0:brief', 'open': ':courts'}.get(action, '') }")

    assert chat.texts() == [said("bot.report_gone", icon="ℹ️")]
    assert chat.buttons() == [f"check:{CUI}:en"]
    assert not sources.calls and not chat.session.of(SendDocument)
    assert await chat.deps.pool.fetchval("SELECT count(*) FROM watch") == 0


async def broken(*args, **kwargs):
    raise OSError("secret words")


@pytest.mark.parametrize(
    ("data", "module", "name"),
    [
        (f"pdf:{CUI}:en", app, "render_pdf"),
        (f"src:{CUI}:en", app, "load_latest"),
        (f"details:{CUI}:en", app, "load_latest"),
        (f"open:{CUI}:en:people", app, "load_latest"),
        (f"watch:{CUI}:en:0", db, "save_watch"),
    ],
)
async def test_a_button_that_fails_says_so(chat, monkeypatch, caplog, data, module, name):
    await chat.say(str(CUI))

    def fail(*args):
        raise OSError("secret words")

    # The PDF is rendered in a thread, by an ordinary function.
    monkeypatch.setattr(module, name, fail if name == "render_pdf" else broken)

    await chat.tap(data)

    assert chat.texts()[-1] == said("bot.action_failed")
    assert "secret words" not in caplog.text


async def test_the_language_cannot_be_read(chat, monkeypatch, caplog):
    monkeypatch.setattr(db, "fetch_lang", broken)

    await chat.say("/start", language="ro")
    assert chat.texts() == [TEXTS["ro"]["bot.start"]]
    await chat.say(str(CUI))
    assert "EXEMPLU SRL" in chat.texts()[-1]
    assert "secret words" not in caplog.text


async def test_the_database_is_down(chat, monkeypatch):
    for name in ("fetch_lang", "count_check", "fetch_report", "fetch_watches"):
        monkeypatch.setattr(db, name, broken)

    await chat.say(str(CUI))
    assert chat.texts()[-1] == said("bot.failed")
    await chat.tap(f"pdf:{CUI}:en")
    assert chat.texts()[-1] == said("bot.action_failed")
    await chat.say("/watches")
    assert chat.texts() == [said("bot.action_failed")]


@pytest.mark.parametrize("data", [f"check:{CUI}:en", f"pdf:{CUI}:en", "lang:0:ro"])
async def test_a_tap_that_cannot_be_answered_is_still_served(chat, data):
    await chat.say(str(CUI))
    chat.session.fail = lambda method: (
        TelegramNetworkError(method, "timeout") if isinstance(method, AnswerCallbackQuery) else None
    )

    requests = await chat.tap(data)

    assert len(requests) > 1
    assert said("bot.action_failed") not in chat.texts()


async def test_a_list_that_fails_says_so(chat, monkeypatch):
    monkeypatch.setattr(db, "fetch_watches", broken)

    await chat.say("/watches")

    assert chat.texts() == [said("bot.action_failed")]


@pytest.mark.parametrize("data", [f"remove:{CUI}:en", f"unwatch:{CUI}:en:0"])
async def test_a_removal_that_fails_is_not_called_done(chat, monkeypatch, data):
    await chat.say(str(CUI))
    await chat.tap(stamped(chat, "watch"))
    monkeypatch.setattr(db, "delete_watch", broken)

    await chat.tap(data)

    (answer,) = chat.session.of(AnswerCallbackQuery)
    assert answer.text == TEXTS["en"]["bot.action_failed"] and answer.show_alert
    assert not chat.session.of(EditMessageReplyMarkup)


async def test_a_removal_is_confirmed_after_it_is_done(chat, monkeypatch):
    await chat.say(str(CUI))
    await chat.tap(stamped(chat, "watch"))

    requests = await chat.tap(f"unwatch:{CUI}:en:0")

    assert requests[0].text == TEXTS["en"]["bot.stopped_watching"]


async def test_the_sample_button_checks(chat):
    await chat.tap(f"check:{CUI}:en")

    assert "EXEMPLU SRL" in chat.texts()[-1]


async def test_watch_list_and_stop(chat):
    await chat.say(str(CUI))
    watch_data = stamped(chat, "watch")

    await chat.tap(watch_data)
    assert len(chat.session.of(EditMessageText)) == 1
    assert chat.buttons()[-1] == watch_data.replace("watch", "unwatch")
    assert chat.texts()[1:] == [TEXTS["en"]["bot.watching"].format(cui=f"<code>{CUI}</code>")]
    assert await db.is_watched(chat.deps.pool, USER, CUI)
    await chat.say(str(CUI))
    assert chat.buttons()[-1].startswith(f"unwatch:{CUI}:en:")

    await chat.say("/watches")
    (listing,) = chat.session.of(SendMessage)
    assert listing.text == said("bot.watches", icon="🔔")
    assert chat.buttons() == [f"remove:{CUI}:en"]
    assert "EXEMPLU SRL" in listing.reply_markup.inline_keyboard[0][0].text
    await chat.say("/watches", user_id=OTHER)
    assert chat.texts() == [said("bot.no_watches", icon="🔔")]

    await chat.tap(f"remove:{CUI}:en", keyboard=listing.reply_markup)
    assert chat.texts() == [said("bot.no_watches", icon="🔔")]
    assert not await db.is_watched(chat.deps.pool, USER, CUI)


async def test_a_watch_keeps_no_names_of_the_details(chat, sources):
    sources.results["courts"] = detailed_courts()
    await chat.say(str(CUI))
    assert SUING_PERSON in await db.fetch_report(chat.deps.pool, CUI, "en")

    await chat.tap(stamped(chat, "watch"))

    stored = await chat.deps.pool.fetchval("SELECT baseline::text FROM watch")
    assert SUING not in stored and SUING_PERSON not in stored
    # The first check compares with these.
    assert "case_keys" in stored


async def test_a_watch_keeps_nothing_of_the_sanctions_list(chat, sources):
    sources.results["sanctions"] = sanctions(1)
    await chat.say(str(CUI))
    assert "sanctions_name_match" in await db.fetch_report(chat.deps.pool, CUI, "en")

    await chat.tap(stamped(chat, "watch"))

    assert "sanctions" not in await chat.deps.pool.fetchval("SELECT baseline::text FROM watch")
    # Nor does the message name the match: only that the list is not watched.
    assert chat.texts()[1:] == [TEXTS["en"]["bot.watching"].format(cui=f"<code>{CUI}</code>")]


async def test_stop_watching_under_the_brief(chat):
    await chat.say(str(CUI))
    await chat.tap(stamped(chat, "watch"))

    await chat.tap(stamped(chat, "unwatch"))

    assert chat.buttons()[-1].startswith(f"watch:{CUI}:en:")
    assert not await db.is_watched(chat.deps.pool, USER, CUI)


async def watched_baseline(chat, user_id=USER) -> str:
    (row,) = await db.fetch_watches(chat.deps.pool, user_id)
    return row["baseline"]


async def test_watching_again_keeps_the_baseline(chat, clock):
    await chat.say(str(CUI))
    watch_data = stamped(chat, "watch")
    await chat.tap(watch_data)
    first = await watched_baseline(chat)
    clock.now += timedelta(days=2)
    await chat.say(str(CUI))

    await chat.tap(watch_data.replace(":en:", ":ro:"))

    assert await watched_baseline(chat) == first
    assert chat.texts() == [TEXTS["ro"]["bot.already_watching"].format(cui=f"<code>{CUI}</code>")]
    assert await chat.deps.pool.fetchval("SELECT lang FROM watch") == "ro"


async def test_watching_under_an_old_brief_shows_the_current_one_first(chat, clock, sources):
    await chat.say(str(CUI))
    old_button = stamped(chat, "watch")
    clock.now += timedelta(days=2)
    loss = HEALTHY_YEAR | {"net_profit": 0, "net_loss": 5}
    sources.results["anaf_financials"] = financials({2024: HEALTHY_YEAR, 2025: loss})
    await chat.say(str(CUI), user_id=OTHER)

    await chat.tap(old_button)

    # In the same message, and only then the watch begins.
    assert [type(r) for r in chat.session.requests[1:]] == [EditMessageText, EditMessageText, SendMessage]
    brief, _, watching = chat.texts()
    assert "Net loss" in brief and "25 December 2026" in brief
    assert "<b>Watching</b>" in watching
    assert "Net loss" in await watched_baseline(chat) or "net_loss" in await watched_baseline(chat)


async def test_watching_under_an_old_alert_shows_the_current_report_in_a_new_message(chat):
    await chat.say(str(CUI))

    await chat.tap(f"watch:{CUI}:en:1")

    report, watching = chat.session.of(SendMessage)
    assert TEXTS["en"]["report.disclaimer"] in report.text and "<b>Watching</b>" in watching.text
    # The alert keeps its text, and both messages get the right button.
    (alert,) = chat.session.of(EditMessageReplyMarkup)
    (edit,) = chat.session.of(EditMessageText)
    assert edit.text == report.text and edit.message_id != alert.message_id
    for request in (alert, edit):
        assert request.reply_markup.inline_keyboard[-1][-1].callback_data.startswith("unwatch:")


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("place", ["alert", "report"])
async def test_the_watch_button_of_a_report_that_is_sent_anew(chat, monkeypatch, place, saved):
    """The buttons of the new message say whether the company is watched, whatever happens to the watch."""
    await chat.say(str(CUI))
    if not saved:
        monkeypatch.setattr(db, "save_watch", broken)
    uneditable = 5000

    def fail(method):
        if isinstance(method, (EditMessageText, EditMessageReplyMarkup)) and method.message_id == uneditable:
            return TelegramBadRequest(method, "Bad Request: message can't be edited")

    chat.session.fail = fail

    await chat.tap(f"watch:{CUI}:en:1{':finances' if place == 'report' else ''}", message_id=uneditable)

    sent = next(r for r in chat.session.requests if isinstance(r, (SendMessage, SendRichMessage)) and r.reply_markup)
    number = chat.session.requests.index(sent) + 1
    keyboards = [sent.reply_markup] + [
        r.reply_markup for r in chat.session.of(EditMessageText) if r.message_id == number
    ]
    last = keyboards[-1].inline_keyboard[-1][-1].callback_data
    assert last.startswith("unwatch:" if saved else "watch:")
    assert last.endswith(":finances" if place == "report" else ":brief")
    assert await db.is_watched(chat.deps.pool, USER, CUI) == saved


async def test_watching_names_the_sources_that_are_incomplete(chat, sources):
    sources.results["courts"] = courts(partial=True)
    sources.results["registry"] = SourceResult(source="registry", status="failed", facts=[])
    await chat.say(str(CUI))

    await chat.tap(stamped(chat, "watch"))

    assert "court cases, trade registry statuses" in chat.texts()[-1]


@pytest.mark.parametrize(
    ("lang", "said"),
    [
        (
            "ro",
            "Nu urmăresc codul de TVA în VIES, contractele publice, licitațiile și proiectele europene și nici lista "
            "de sancțiuni a UE.",
        ),
        (
            "en",
            "I do not watch the VAT number in VIES, public contracts, EU tenders, EU-funded projects or the EU "
            "sanctions list.",
        ),
    ],
)
async def test_watching_says_what_it_does_not_follow(chat, lang, said):
    await chat.say(str(CUI), language=lang)

    await chat.tap(stamped(chat, "watch"))

    assert said in chat.texts()[-1]


async def test_a_source_that_watches_do_not_follow_is_not_named_when_watching(chat, sources):
    sources.results["vies"] = SourceResult(source="vies", status="failed", facts=[])
    await chat.say(str(CUI))

    await chat.tap(stamped(chat, "watch"))

    assert chat.texts()[-1] == TEXTS["en"]["bot.watching"].format(cui=f"<code>{CUI}</code>")


@pytest.mark.parametrize("action", ["unwatch", "remove"])
async def test_one_user_cannot_touch_another_users_watch(chat, action):
    for user_id in (USER, OTHER):
        await chat.say(str(CUI), user_id=user_id)
        await chat.tap(stamped(chat, "watch"), user_id=user_id)

    await chat.tap(f"remove:{CUI}:en" if action == "remove" else f"unwatch:{CUI}:en:0")

    assert not await db.is_watched(chat.deps.pool, USER, CUI)
    assert await db.is_watched(chat.deps.pool, OTHER, CUI)


async def test_bad_button_data_does_nothing(chat, sources):
    requests = await chat.tap("check:14399841:en")

    assert [type(r) for r in requests] == [AnswerCallbackQuery]
    assert not sources.calls


# --- Running ---


async def test_the_commands_are_registered_in_both_languages(chat):
    await app.register_commands(chat.bot)

    english, romanian = chat.session.of(SetMyCommands)
    assert (english.language_code, romanian.language_code) == (None, "ro")
    for request in (english, romanian):
        assert [command.command for command in request.commands] == ["start", "check", "compare", "watches"]
    assert english.commands[0].description != romanian.commands[0].description


def polling_session(bot, outcome):
    """GetUpdates takes a moment, and then answers or raises as `outcome` says."""
    make_request = bot.session.make_request

    async def slow(bot_, method, timeout=None):  # noqa: ASYNC109 - aiogram's signature
        if isinstance(method, GetUpdates):
            await asyncio.sleep(0.01)
        return await make_request(bot_, method, timeout)

    bot.session.make_request = slow
    bot.session.fail = outcome


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
async def test_a_signal_stops_polling_and_the_scheduler(chat, monkeypatch, sig):
    stopped = []

    async def watch_forever(bot, deps):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(True)

    monkeypatch.setattr(app, "watch_forever", watch_forever)
    polling_session(chat.bot, lambda method: None)
    serving = asyncio.create_task(app.serve(chat.deps, chat.bot))
    # Twice: the first has then answered, and the scheduler has had its turn.
    await until(lambda: len(chat.session.of(GetUpdates)) > 1)

    os.kill(os.getpid(), sig)
    await asyncio.wait_for(serving, 5)

    assert stopped == [True]


async def test_stopping_the_bot_cancels_a_running_check(chat, sources, monkeypatch):
    async def watch_forever(bot, deps):
        await asyncio.Event().wait()

    monkeypatch.setattr(app, "watch_forever", watch_forever)
    sources.behaviour["courts"] = asyncio.Event().wait
    pending = [message(USER, str(CUI))]
    polling_session(chat.bot, lambda method: None)
    make_request = chat.bot.session.make_request

    async def deliver(bot, method, timeout=None):  # noqa: ASYNC109 - aiogram's signature
        response = await make_request(bot, method, timeout)
        if isinstance(method, GetUpdates) and pending:
            return [pending.pop()]
        return response

    chat.bot.session.make_request = deliver
    serving = asyncio.create_task(app.serve(chat.deps, chat.bot))
    await until(lambda: "courts" in sources.called())

    os.kill(os.getpid(), signal.SIGINT)
    await asyncio.wait_for(serving, 5)

    assert chat.texts()[-1] == said("bot.interrupted")


async def test_the_scheduler_starts_only_once_polling_works(chat, monkeypatch):
    started = []

    async def watch_forever(bot, deps):
        started.append(len(chat.session.of(GetUpdates)))
        await asyncio.Event().wait()

    monkeypatch.setattr(app, "watch_forever", watch_forever)
    failures = [TelegramNetworkError, TelegramNetworkError]

    def outcome(method):
        if isinstance(method, GetUpdates) and failures:
            return failures.pop()(method, "timeout")

    polling_session(chat.bot, outcome)
    serving = asyncio.create_task(app.serve(chat.deps, chat.bot))
    await until(lambda: started)

    os.kill(os.getpid(), signal.SIGINT)
    await asyncio.wait_for(serving, 5)

    assert started[0] >= 3


async def test_a_token_in_use_elsewhere_is_said_clearly(chat, caplog, monkeypatch):
    started = []

    async def watch_forever(bot, deps):
        started.append(True)

    monkeypatch.setattr(app, "watch_forever", watch_forever)
    polling_session(
        chat.bot,
        lambda method: (
            TelegramConflictError(method, "terminated by other getUpdates request")
            if isinstance(method, GetUpdates)
            else None
        ),
    )

    with pytest.raises(app.PollingConflict):
        await asyncio.wait_for(app.serve(chat.deps, chat.bot), 5)

    assert "another process uses this bot token" in caplog.text
    # A second instance checks nothing and sends no alerts.
    assert started == []


async def test_watching_from_an_older_period_keeps_it_open(chat, sources):
    sources.older = Older(facts=financials({2021: HEALTHY_YEAR, 2022: HEALTHY_YEAR}).facts, since=2008)
    await chat.say(str(CUI))

    await chat.tap(f"open:{CUI}:en:finances2", message_id=SHOWN)

    (edit,) = chat.session.of(EditMessageText)
    assert "<b>Finances · 2021–2022</b>" in text_of(edit)
    assert "▾ 📊 Finances" in [b.text for row in edit.reply_markup.inline_keyboard for b in row]
    newer = f"open:{CUI}:en:finances"
    assert edit.reply_markup.inline_keyboard[0][0].callback_data == newer

    for action, other in (("watch", "unwatch"), ("unwatch", "watch")):
        await chat.tap(stamped(chat, action), message_id=SHOWN)
        (edit,) = chat.session.of(EditMessageText)
        assert "<b>Finances · 2021–2022</b>" in text_of(edit)
        assert edit.reply_markup.inline_keyboard[0][0].callback_data == newer
        watch = edit.reply_markup.inline_keyboard[-1][-1].callback_data
        assert watch.startswith(f"{other}:") and watch.endswith(":finances2")
        chat.session.requests[:] = [edit]


# --- The report before the courts answer ---

PENDING = "⏳ Court cases are still being checked"


@pytest.fixture
def slow_courts(sources, monkeypatch):
    """Courts that answer only once the returned event is set, and a short wait for the preliminary report."""
    monkeypatch.setattr(report_module, "_PRELIMINARY_AFTER_SECONDS", 0.05)
    release = asyncio.Event()
    sources.behaviour["courts"] = release.wait
    return release


async def checking(chat, release, shown=PENDING, **options):
    """Run a check, letting the courts answer once the preliminary report is in the chat."""
    check = asyncio.create_task(chat.say(str(CUI), **options))
    await until(lambda: any(shown in text for text in chat.texts()))
    release.set()
    return await check


@pytest.mark.parametrize(
    ("language", "pending"),
    [("en", PENDING), ("ro", "⏳ Dosarele din instanță sunt încă în curs de verificare")],
)
async def test_slow_courts_show_the_report_and_then_the_final_one(chat, slow_courts, language, pending):
    requests = await checking(chat, slow_courts, pending, language=language)

    *_, preliminary, final = requests
    assert "EXEMPLU SRL" in preliminary.text and pending in preliminary.text
    assert preliminary.reply_markup is None
    assert f"{TEXTS[language]['report.flags']}:" not in preliminary.text
    assert TEXTS[language]["source.courts"] not in preliminary.text.replace(pending[2:], "").lower()
    assert pending not in final.text and final.reply_markup
    assert preliminary.message_id == final.message_id
    assert len(chat.session.of(SendMessage)) == 1


async def test_the_preliminary_report_takes_the_place_of_the_list_too(chat, slow_courts):
    reply = await listed(chat)
    check = asyncio.create_task(pick(chat, reply))
    await until(lambda: any(PENDING in text for text in chat.texts()))
    slow_courts.set()
    await check

    assert not chat.session.of(SendMessage)
    assert {edit.message_id for edit in chat.session.of(EditMessageText)} == {LISTED}
    assert f"list:{CUI}:en" in chat.buttons() and state(chat) == ("brief", "brief")


@pytest.mark.parametrize("error", ["network", "server", "bad request", "flood"])
async def test_a_preliminary_report_that_cannot_be_sent(chat, slow_courts, caplog, error):
    def fail(method):
        if isinstance(method, EditMessageText) and PENDING in method.text:
            slow_courts.set()
            return {
                "network": TelegramNetworkError(method, "secret"),
                "server": TelegramServerError(method, "secret"),
                "bad request": TelegramBadRequest(method, "secret"),
                "flood": TelegramRetryAfter(method, "secret", 30),
            }[error]

    chat.session.fail = fail

    requests = await asyncio.wait_for(chat.say(str(CUI)), 10)

    assert "EXEMPLU SRL" in requests[-1].text and PENDING not in requests[-1].text
    # After a network error Telegram may still apply the edit, so only a new message is safe.
    assert requests[-1].reply_markup and len(chat.session.of(SendMessage)) == (
        2 if error in ("network", "server") else 1
    )
    assert "the preliminary report could not be shown: Telegram" in caplog.text
    assert "secret" not in caplog.text


async def test_progress_does_not_cover_the_preliminary_report(chat, slow_courts):
    """The courts' progress line comes after it, and is not shown."""
    requests = await checking(chat, slow_courts)

    first = next(number for number, request in enumerate(requests) if PENDING in request.text)
    assert len(requests) == first + 2


async def test_stopping_the_bot_after_the_preliminary_report_says_interrupted(chat, slow_courts):
    check = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, str(CUI))))
    await until(lambda: any(PENDING in text for text in chat.texts()))

    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check

    assert chat.texts()[-1] == said("bot.interrupted")


# --- A preliminary report that Telegram applies late ---

_LIMIT = 0.3


class Screen:
    """What the messages end up showing: an edit of the preliminary report takes `delay` seconds, or never ends."""

    def __init__(self, chat, release, delay):
        self.messages: dict[int, tuple[str, bool]] = {}
        self.started = False
        make_request = chat.session.make_request

        async def apply(bot, method, timeout=None):  # noqa: ASYNC109 - aiogram's signature
            if isinstance(method, EditMessageText) and PENDING in method.text:
                self.started = True
                release.set()
                await (asyncio.Event().wait() if delay is None else asyncio.sleep(delay))
            result = await make_request(bot, method, timeout)
            if isinstance(method, (SendMessage, EditMessageText)):
                number = result.message_id if isinstance(method, SendMessage) else method.message_id
                self.messages[number] = (method.text, method.reply_markup is not None)
            return result

        chat.session.make_request = apply

    def states(self) -> list[tuple[bool, bool]]:
        """Of each message: whether it says that the courts are being checked, and whether it has buttons."""
        return [(PENDING in text, keyboard) for _, (text, keyboard) in sorted(self.messages.items())]


@pytest.fixture
def limit(monkeypatch):
    monkeypatch.setattr(app, "_PRELIMINARY_EDIT_SECONDS", _LIMIT)


async def test_an_edit_that_ends_in_time_is_followed_by_the_final_report(chat, slow_courts, limit):
    screen = Screen(chat, slow_courts, _LIMIT / 2)

    await asyncio.wait_for(chat.say(str(CUI)), 10)

    assert screen.states() == [(False, True)]


async def test_an_edit_that_ends_too_late_cannot_cover_the_final_report(chat, slow_courts, limit):
    screen = Screen(chat, slow_courts, _LIMIT * 2)

    await asyncio.wait_for(chat.say(str(CUI)), 10)

    # The first message got the preliminary report after all, and the final one is a message of its own.
    assert screen.states() == [(True, False), (False, True)]


async def test_an_edit_that_never_ends_leaves_no_task_when_the_bot_stops(chat, slow_courts, limit):
    screen = Screen(chat, slow_courts, None)
    before = asyncio.all_tasks()
    check = asyncio.create_task(chat.say(str(CUI)))
    await until(lambda: any(keyboard for _, keyboard in screen.messages.values()))
    assert screen.states() == [(False, False), (False, True)]
    # A new check does not wait for that edit.
    await asyncio.sleep(0.05)
    again = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, "/check " + str(CUI))))
    await asyncio.wait_for(again, 5)
    assert not any(text == said("bot.busy", icon="⏳") for text in chat.texts())

    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check
    await asyncio.sleep(0.05)

    assert asyncio.all_tasks() <= before


async def test_the_buttons_and_the_list_belong_to_the_message_sent_anew(chat, slow_courts, limit):
    reply = await listed(chat)
    Screen(chat, slow_courts, _LIMIT * 2)

    await asyncio.wait_for(pick(chat, reply), 10)

    (sent,) = chat.session.of(SendMessage)
    assert f"list:{CUI}:en" in chat.buttons() and sent.reply_markup
    number = chat.session.requests.index(sent) + 1
    await chat.tap(f"list:{CUI}:en", message_id=number)
    (edit,) = chat.session.of(EditMessageText)
    assert edit.message_id == number and same_buttons(edit, reply)


@pytest.mark.parametrize("delay", [None, _LIMIT / 4])
async def test_stopping_the_bot_during_the_preliminary_edit(chat, slow_courts, monkeypatch, delay):
    monkeypatch.setattr(app, "_SHUTDOWN_SECONDS", 1)
    # The courts stay open.
    screen = Screen(chat, asyncio.Event(), delay)
    before = asyncio.all_tasks()
    check = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, str(CUI))))
    await until(lambda: screen.started)

    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(check, 3)
    await asyncio.sleep(0.05)

    shown = [text for _, (text, _) in sorted(screen.messages.items())]
    assert shown[-1] == said("bot.interrupted")
    assert len(shown) == (2 if delay is None else 1)
    assert asyncio.all_tasks() <= before


async def test_no_preliminary_report_while_telegram_asks_to_wait(chat, slow_courts, claude):
    def fail(method):
        if isinstance(method, EditMessageText) and "EXEMPLU" not in method.text:
            return TelegramRetryAfter(method, "flood", 30)

    chat.session.fail = fail
    check = asyncio.create_task(chat.say(str(CUI)))
    await until(lambda: claude.requests)
    await asyncio.sleep(0.3)
    slow_courts.set()
    requests = await check

    assert not any(PENDING in (getattr(request, "text", None) or "") for request in requests)


def unanswered(chat, release, also=lambda method: None):
    """The edit of the preliminary report gets no answer. `also` fails other requests."""

    def fail(method):
        if isinstance(method, EditMessageText) and PENDING in method.text:
            release.set()
            return TelegramNetworkError(method, "secret")
        return also(method)

    chat.session.fail = fail


async def test_stopping_the_bot_after_an_unanswered_preliminary_edit(chat, sources, slow_courts):
    unanswered(chat, asyncio.Event())
    check = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, str(CUI))))
    await until(lambda: any(PENDING in text for text in chat.texts()))

    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check

    assert chat.texts()[-1] == said("bot.interrupted") and isinstance(chat.session.requests[-1], SendMessage)


def fails_the_report(times, attempts: list):
    """The new message with the final report does not get through the first `times` times."""

    def fail(method):
        if isinstance(method, SendMessage) and "EXEMPLU" in method.text:
            attempts.append(method)
            if len(attempts) <= times:
                return TelegramNetworkError(method, "secret")

    return fail


@pytest.mark.parametrize(("times", "made"), [(1, 2), (99, 2)])
async def test_the_report_sent_anew_is_retried_like_an_edit(chat, slow_courts, times, made):
    attempts = []
    unanswered(chat, slow_courts, fails_the_report(times, attempts))
    before = asyncio.all_tasks()

    await asyncio.wait_for(chat.say(str(CUI)), 10)

    assert len(attempts) == made
    assert asyncio.all_tasks() <= before


async def test_a_report_that_cannot_be_sent_anew_leaves_no_edit_behind(chat, slow_courts, limit):
    screen = Screen(chat, slow_courts, None)
    chat.session.fail = fails_the_report(99, [])
    before = asyncio.all_tasks()

    await asyncio.wait_for(chat.say(str(CUI)), 10)
    await asyncio.sleep(0.05)

    assert screen.started and asyncio.all_tasks() <= before


async def waiting_for_the_edit(chat, check):
    """Return once the report is built and stored, and the check waits for the preliminary edit."""
    async with asyncio.timeout(5):
        while not await chat.deps.pool.fetchval("SELECT count(*) FROM report_cache"):  # noqa: ASYNC110 - no event
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    assert not check.done()


@pytest.mark.parametrize("picked", [False, True])
@pytest.mark.parametrize("sent", [True, False])
async def test_stopping_the_bot_once_the_report_is_built(chat, slow_courts, monkeypatch, picked, sent):
    monkeypatch.setattr(app, "_SHUTDOWN_SECONDS", 1)
    reply = await listed(chat) if picked else None
    Screen(chat, slow_courts, None)
    if not sent:
        chat.session.fail = fails_the_report(99, [])
    before = asyncio.all_tasks()
    check = asyncio.create_task(pick(chat, reply) if picked else chat.say(str(CUI)))
    await waiting_for_the_edit(chat, check)

    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(check, 3)
    await asyncio.sleep(0.05)

    last = chat.session.requests[-1]
    buttons = [b.callback_data for row in last.reply_markup.inline_keyboard for b in row] if last.reply_markup else []
    assert isinstance(last, SendMessage)
    if sent:
        assert "EXEMPLU SRL" in last.text and f"pdf:{CUI}:en" in buttons
        assert said("bot.interrupted") not in chat.texts()
    else:
        assert last.text == said("bot.interrupted")
        assert buttons == (
            [b.callback_data for row in reply.reply_markup.inline_keyboard for b in row] if picked else []
        )
    assert asyncio.all_tasks() <= before


# --- Comparing ---


def table_of(chat) -> str:
    """The comparison that the chat shows last."""
    return next(text for text in reversed(chat.texts()) if "<table" in text)


def compared(*cuis) -> list[str]:
    return [f"report:{cui}:en" for cui in cuis]


def checks(sources) -> list[int]:
    return [call[1] for call in sources.calls if call[0] == "anaf_company"]


async def used(chat) -> int:
    return await chat.deps.pool.fetchval("SELECT coalesce(sum(used), 0) FROM daily_checks")


@pytest.mark.parametrize(
    ("text", "cuis"),
    [
        (f"{CUI} 19", [CUI, 19]),
        (f"RO{CUI}, 19;\n27", [CUI, 19, 27]),
        (f"/compare {CUI} 19", [CUI, 19]),
        (f"/compare {CUI},19,27", [CUI, 19, 27]),
        ("/compare 19 27", [19, 27]),
        (f"19 {CUI} 19", [19, CUI]),
    ],
)
async def test_several_cuis_are_compared_one_after_the_other(chat, sources, text, cuis):
    await chat.say(text)

    progress, *edits = chat.session.requests
    assert isinstance(progress, SendMessage) and f"1 of {len(cuis)}" in progress.text
    assert [edit.message_id for edit in edits] == [1] * len(edits)
    assert [f"{n} of {len(cuis)}" in edit.text for n, edit in enumerate(edits[:-1], 2)] == [True] * (len(cuis) - 1)
    assert checks(sources) == cuis and await used(chat) == len(cuis)
    assert table_of(chat) == text_of(edits[-1])
    assert chat.buttons() == compared(*cuis)
    assert all(str(cui) in table_of(chat) for cui in cuis)


async def test_the_same_cui_twice_is_an_ordinary_check(chat, sources):
    await chat.say(f"{CUI} RO{CUI}")

    assert checks(sources) == [CUI] and "<table" not in str(chat.texts())
    assert f"pdf:{CUI}:en" in chat.buttons()


@pytest.mark.parametrize("language", ["en", "ro"])
@pytest.mark.parametrize("text", ["/compare", f"/compare {CUI}", f"/compare {CUI} {CUI}", "/compare EXEMPLU SRL"])
async def test_the_command_without_two_companies_explains_itself(chat, sources, text, language):
    await chat.say(text, language=language)

    assert chat.texts() == [said("bot.compare_usage", language, icon="ℹ️")]
    assert not sources.calls


@pytest.mark.parametrize("command", ["", "/compare "])
async def test_at_most_three_are_compared(chat, sources, command):
    await chat.say(f"{command}{CUI} 19 27 35")

    assert chat.texts() == [said("bot.compare_many", icon="ℹ️")]
    assert not sources.calls


async def test_a_company_that_anaf_does_not_know_keeps_its_column(chat, sources, monkeypatch):
    fetch = app.build_report

    async def build_report(cui, *args, **kwargs):
        if cui == 19:
            return Refusal(reason="not_found")
        if cui == 27:
            raise OSError("secret words")
        return await fetch(cui, *args, **kwargs)

    monkeypatch.setattr(app, "build_report", build_report)

    await chat.say(f"{CUI} 19 27")

    text = table_of(chat)
    assert TEXTS["en"]["refusal.not_found"] in text and TEXTS["en"]["bot.failed"] in text
    assert "EXEMPLU SRL" in text and "secret" not in text
    assert chat.buttons() == compared(CUI)


async def test_a_failed_check_is_logged_by_its_kind_only(chat, monkeypatch, caplog):
    async def build_report(*args, **kwargs):
        raise OSError("secret words")

    monkeypatch.setattr(app, "build_report", build_report)

    await chat.say(f"{CUI} 19")

    assert "OSError" in caplog.text and "secret words" not in caplog.text


async def test_the_daily_limit_reached_midway(chat, sources):
    chat.deps = replace(chat.deps, settings=settings(allowed_user_ids=[USER], daily_reports_total=2))
    chat.dispatcher = app.create_dispatcher(chat.deps)

    await chat.say(f"{CUI} 19 27")

    assert checks(sources) == [CUI, 19]
    assert TEXTS["en"]["refusal.daily_limit"] in table_of(chat)
    assert chat.buttons() == compared(CUI, 19)


async def test_reports_that_are_still_fresh_are_reused(chat, sources):
    await chat.say(str(CUI))
    sources.calls.clear()

    await chat.say(f"{CUI} 19")

    assert checks(sources) == [19] and await used(chat) == 2


async def test_no_preliminary_report_in_a_comparison(chat, slow_courts):
    check = asyncio.create_task(chat.say(f"{CUI} 19"))
    await until(lambda: chat.texts())
    await asyncio.sleep(0.2)
    assert not any(PENDING in text for text in chat.texts())
    slow_courts.set()
    await check

    assert table_of(chat)


async def test_one_thing_at_a_time_while_comparing(chat, sources):
    release = asyncio.Event()
    sources.behaviour["courts"] = release.wait
    first = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, f"{CUI} 19")))
    try:
        async with asyncio.timeout(5):
            await until(lambda: "courts" in sources.called())
            for text in (str(CUI), f"27 {CUI}"):
                await chat.say(text)
                assert chat.texts() == [said("bot.busy", icon="⏳")]
    finally:
        release.set()
    await first
    await chat.say(str(CUI))
    assert said("bot.busy", icon="⏳") not in chat.texts()


async def test_stopping_the_bot_during_a_comparison(chat, sources):
    sources.behaviour["courts"] = asyncio.Event().wait
    check = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, f"{CUI} 19")))
    await until(lambda: "courts" in sources.called())

    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check

    assert chat.texts()[-1] == said("bot.interrupted")


async def test_a_comparison_that_cannot_replace_its_progress_is_sent_anew(chat):
    chat.session.fail = lambda method: TelegramBadRequest(method, "no") if isinstance(method, EditMessageText) else None

    await chat.say(f"{CUI} 19")

    assert chat.session.of(SendRichMessage) and chat.buttons()[-2:] == compared(CUI, 19)


async def test_the_report_button_of_a_comparison_checks_nothing(chat, sources):
    await chat.say(f"{CUI} 19")
    sources.calls.clear()

    await chat.tap("report:19:en")

    assert "pdf:19:en" in chat.buttons() and isinstance(chat.session.requests[-1], SendMessage)
    assert not sources.calls


# --- The compare button ---


async def press(chat, cui=CUI, language="en", **options):
    requests = await chat.tap(f"compare:{cui}:{language}", **options)
    assert chat.texts() == [TEXTS[language]["bot.compare_ask"].format(cui=f"<code>{cui}</code>")]
    return requests


@pytest.mark.parametrize(
    ("answer", "cuis"),
    [("19", [CUI, 19]), ("RO19, 27", [CUI, 19, 27]), (f"19 {CUI}", [CUI, 19])],
)
async def test_the_answer_to_the_compare_button(chat, sources, clock, answer, cuis):
    await chat.say(str(CUI))
    await press(chat)
    sources.calls.clear()
    clock.now += timedelta(minutes=10)

    await chat.say(answer)

    assert chat.buttons() == compared(*cuis)
    # The first one is taken from its stored report.
    assert checks(sources) == cuis[1:]


async def test_an_answer_that_is_too_late_is_an_ordinary_message(chat, sources, clock):
    await press(chat)
    clock.now += timedelta(minutes=10, seconds=1)

    await chat.say("19")

    assert checks(sources) == [19] and "<table" not in str(chat.texts())


async def test_only_the_next_text_is_the_answer(chat, sources):
    await press(chat)
    await chat.say("19")
    sources.calls.clear()

    await chat.say("27")

    assert checks(sources) == [27] and "<table" not in str(chat.texts())


async def test_the_same_company_as_the_answer_is_an_ordinary_check(chat, sources):
    await press(chat)

    await chat.say(str(CUI))

    assert f"pdf:{CUI}:en" in chat.buttons() and "<table" not in str(chat.texts())


async def test_too_many_as_the_answer(chat, sources):
    await press(chat)

    await chat.say("19 27 35")

    assert chat.texts() == [still(said("bot.compare_many", icon="ℹ️"))] and not sources.calls
    await chat.say("19")
    assert chat.buttons() == compared(CUI, 19)


@pytest.mark.parametrize(
    "end",
    ["/start", "/watches", "/check 27", "/nothing", "/compare", "open", "lang:0:en", "report:19:en", "remove:19:en"],
)
async def test_a_command_or_another_button_ends_the_wait(chat, sources, end):
    await press(chat)
    if end.startswith("/"):
        await chat.say(end)
    else:
        await chat.tap(f"open:{CUI}:en:risk" if end == "open" else end)
    sources.calls.clear()

    await chat.say("19")

    assert "<table" not in str(chat.texts())


async def test_the_wait_is_of_one_user(chat, sources):
    await press(chat)

    await chat.say("19", user_id=OTHER)
    assert checks(sources) == [19] and "<table" not in str(chat.texts())

    await chat.say("27")
    assert chat.buttons() == compared(CUI, 27)


async def test_the_wait_is_not_stored_or_logged(chat, caplog):
    caplog.set_level(logging.DEBUG)
    await add_company(chat, 19, "ZARVON SRL")

    await press(chat)
    assert await chat.stored() == 0
    await chat.say("secret words")

    assert "secret" not in caplog.text


async def test_the_one_company_of_the_name_is_compared_at_once(chat, sources):
    await add_company(chat, 19, "ZARVON SRL")
    await press(chat)

    await chat.say("zarvon")

    assert chat.buttons() == compared(CUI, 19)


async def test_a_choice_from_the_list_continues_the_comparison(chat, sources):
    await add_company(chat, 19, "ZARVON SRL")
    await add_company(chat, 27, "ZARVON TRANS SRL")
    await press(chat)
    await chat.say("zarvon")
    (reply,) = chat.session.of(SendMessage)
    assert chat.buttons() == ["pick:19:en", "pick:27:en"] and not sources.calls

    await chat.tap("pick:27:en", keyboard=reply.reply_markup, message_id=1)

    assert not chat.session.of(SendMessage)
    assert {edit.message_id for edit in chat.session.of(EditMessageText)} == {1}
    assert chat.buttons() == compared(CUI, 27)


@pytest.mark.parametrize("between", ["/start", "button", "text", "late", "another list"])
async def test_a_choice_after_the_wait_has_ended_is_an_ordinary_one(chat, sources, clock, between):
    await add_company(chat, 19, "ZARVON SRL")
    await add_company(chat, 27, "ZARVON TRANS SRL")
    await press(chat)
    await chat.say("zarvon")
    (reply,) = chat.session.of(SendMessage)
    listed_as = 1
    match between:
        case "/start":
            await chat.say("/start")
        case "button":
            await chat.tap("lang:0:en")
        case "text":
            await chat.say("/nothing")
        case "late":
            clock.now += timedelta(minutes=11)
        case "another list":
            listed_as = 99

    await chat.tap("pick:27:en", keyboard=reply.reply_markup, message_id=listed_as)

    assert "<table" not in str(chat.texts()) and "pdf:27:en" in chat.buttons()


@pytest.mark.parametrize(("name", "key"), [("zz", "find.length"), ("zarvon", "find.not_imported")])
async def test_a_name_that_cannot_be_searched_keeps_the_wait(chat, sources, name, key):
    await press(chat)

    await chat.say(name)

    (text,) = chat.texts()
    assert text.endswith(f"\n\n{TEXTS['en']['bot.compare_still']}")
    await chat.say("19")
    assert chat.buttons() == compared(CUI, 19)


@pytest.mark.parametrize("language", ["en", "ro"])
@pytest.mark.parametrize(
    ("answer", "key"), [("14399841", "cui.check_digit"), ("19 14399841", "bot.compare_check_digit")]
)
async def test_a_mistyped_cui_as_the_answer(chat, sources, language, answer, key):
    await press(chat, language=language)

    await chat.say(answer, language=language)

    text = messages.notice(TEXTS[language][key].format(cui="<code>14399841</code>"))
    assert chat.texts() == [still(text, language)] and not sources.calls
    await chat.say("19", language=language)
    assert chat.buttons() == [f"report:{CUI}:{language}", f"report:19:{language}"]


async def test_a_name_that_no_company_has_keeps_the_wait(chat, sources):
    await add_company(chat, 19, "ZARVON SRL")
    await press(chat)

    await chat.say("qqqqqq")

    assert chat.texts()[0].endswith(TEXTS["en"]["bot.compare_still"])
    await chat.say("19")
    assert chat.buttons() == compared(CUI, 19)


async def test_the_kept_wait_ends_ten_minutes_after_the_button(chat, sources, clock):
    await press(chat)
    clock.now += timedelta(minutes=9)
    await chat.say("14399841")
    clock.now += timedelta(minutes=1, seconds=1)

    await chat.say("19")

    assert checks(sources) == [19] and "<table" not in str(chat.texts())


@pytest.mark.parametrize("end", ["/start", "/nothing", "lang:0:en"])
async def test_a_command_or_a_button_ends_the_kept_wait(chat, sources, end):
    await press(chat)
    await chat.say("14399841")

    await (chat.say(end) if end.startswith("/") else chat.tap(end))
    await chat.say("19")

    assert checks(sources) == [19] and "<table" not in str(chat.texts())


@pytest.mark.parametrize("language", ["en", "ro"])
@pytest.mark.parametrize("text", ["14399840 1590083", "14399840 și 1590083"])
async def test_the_mistyped_one_of_several_cuis_is_named(chat, sources, language, text):
    await chat.say(text, language=language)

    said_ = TEXTS[language]["bot.compare_check_digit"].format(cui="<code>1590083</code>")
    assert chat.texts() == [messages.notice(said_)] and not sources.calls


@pytest.mark.parametrize("text", ["14399840/19", "14399840 and 19", "14399840 și 19"])
async def test_words_between_cuis_compare_them(chat, sources, text):
    await chat.say(text)

    assert chat.buttons() == compared(CUI, 19)


async def picked_to_compare(chat) -> list[str]:
    """The compare button, a name as the answer, and a choice from its list, which the comparison replaces."""
    await add_company(chat, 19, "ZARVON SRL")
    await add_company(chat, 27, "ZARVON TRANS SRL")
    await press(chat)
    await chat.say("zarvon")
    (reply,) = chat.session.of(SendMessage)
    await chat.tap("pick:27:en", keyboard=reply.reply_markup, message_id=1)
    return ["pick:19:en", "pick:27:en"]


async def test_a_comparison_that_fails_brings_the_list_back(chat, sources, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("secret")

    monkeypatch.setattr(app.compare, "table", fail)

    listed = await picked_to_compare(chat)

    last = chat.session.requests[-1]
    assert isinstance(last, EditMessageText) and last.message_id == 1 and last.text == said("bot.failed")
    assert [b.callback_data for row in last.reply_markup.inline_keyboard for b in row] == listed
    await chat.tap("pick:19:en", keyboard=last.reply_markup, message_id=1)
    assert "list:19:en" in chat.buttons()


async def test_stopping_the_bot_during_a_comparison_brings_the_list_back(chat, sources):
    release = asyncio.Event()
    sources.behaviour["courts"] = release.wait
    comparing = asyncio.create_task(picked_to_compare(chat))
    await until(lambda: "courts" in sources.called())

    comparing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await comparing

    last = chat.session.requests[-1]
    assert last.text == said("bot.interrupted")
    assert [b.callback_data for row in last.reply_markup.inline_keyboard for b in row] == ["pick:19:en", "pick:27:en"]


async def test_a_button_pressed_while_the_name_is_searched_ends_the_wait(chat, sources, monkeypatch):
    await add_company(chat, 19, "ZARVON SRL")
    await add_company(chat, 27, "ZARVON TRANS SRL")
    searching, release = asyncio.Event(), asyncio.Event()
    find = app.find_companies

    async def slow(pool, name):
        searching.set()
        await release.wait()
        return await find(pool, name)

    monkeypatch.setattr(app, "find_companies", slow)
    await press(chat)
    answer = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, "zarvon")))
    await asyncio.wait_for(searching.wait(), 5)
    await chat.say("/start")
    release.set()
    await answer
    listed_as = chat.session.requests.index(chat.session.of(SendMessage)[-1]) + 1

    await chat.tap("pick:27:en", message_id=listed_as)

    assert "<table" not in str(chat.texts())


@pytest.mark.parametrize("text", ["10004, 10012", "RO10004 RO10012", "10004\n10012", "answer"])
async def test_two_short_cuis_are_two_companies(chat, sources, text):
    if text == "answer":
        await press(chat)
        text = "10004, 10012"
        cuis = [CUI, 10004, 10012]
    else:
        cuis = [10004, 10012]

    await chat.say(text)

    assert checks(sources) == cuis and chat.buttons() == compared(*cuis)


def refuses_tables(method):
    if isinstance(method, SendRichMessage) or getattr(method, "rich_message", None):
        return TelegramBadRequest(method, "secret")
    return None


@pytest.mark.parametrize("language", ["en", "ro"])
async def test_a_table_that_telegram_refuses_is_sent_as_text(chat, caplog, language):
    chat.session.fail = refuses_tables

    await chat.say(f"{CUI} 19", language=language)

    last = chat.session.requests[-1]
    assert isinstance(last, EditMessageText) and last.message_id == 1 and last.parse_mode == "HTML"
    assert "EXEMPLU SRL" in last.text and "<table" not in last.text
    assert TEXTS[language]["finances.net_revenue"] in last.text
    assert [b.callback_data for row in last.reply_markup.inline_keyboard for b in row] == [
        f"report:{CUI}:{language}",
        f"report:19:{language}",
    ]
    assert "TelegramBadRequest" in caplog.text and "secret" not in caplog.text


async def test_a_question_that_cannot_be_sent_leaves_no_wait(chat, sources):
    chat.session.fail = lambda method: (
        TelegramBadRequest(method, "no") if isinstance(method, SendMessage) and "⚖️" in method.text else None
    )
    await chat.tap(f"compare:{CUI}:en")
    chat.session.fail = lambda method: None

    await chat.say("19")

    assert checks(sources) == [19] and "<table" not in str(chat.texts())


@pytest.mark.parametrize("how", ["cui", "name", "list"])
async def test_the_wait_is_kept_while_another_check_runs(chat, sources, how):
    await add_company(chat, 19, "ZARVON SRL")
    if how == "list":
        await add_company(chat, 27, "ZARVON TRANS SRL")
    release = asyncio.Event()
    sources.behaviour["courts"] = release.wait
    running = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, "/check 35")))
    try:
        async with asyncio.timeout(5):
            # All but the courts have shown their progress, which must not come among the answers below.
            await until(lambda: len(chat.texts()) == 9)
            await press(chat)
            if how == "list":
                await chat.say("zarvon")
                (reply,) = chat.session.of(SendMessage)
                await chat.tap("pick:19:en", keyboard=reply.reply_markup, message_id=1)
            else:
                await chat.say("19" if how == "cui" else "zarvon")
            assert chat.texts() == [said("bot.busy", icon="⏳")]
    finally:
        release.set()
    await running

    if how == "list":
        await chat.tap("pick:19:en", keyboard=reply.reply_markup, message_id=1)
    else:
        await chat.say("19")

    assert chat.buttons() == compared(CUI, 19)


@pytest.mark.parametrize("language", ["en", "ro"])
@pytest.mark.parametrize("text", ["/compare 14399841 19", "/compare 19, RO 14399841", "/compare 14399841"])
async def test_the_command_says_which_number_is_mistyped(chat, sources, caplog, text, language):
    caplog.set_level(logging.DEBUG)

    await chat.say(text, language=language)

    expected = TEXTS[language]["bot.compare_check_digit"].format(cui="<code>14399841</code>")
    assert chat.texts() == [messages.notice(expected)] and not sources.calls
    assert "14399841" not in caplog.text
