import asyncio
import logging
import os
import re
import signal
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import count

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramConflictError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageReplyMarkup,
    EditMessageText,
    GetUpdates,
    SendDocument,
    SendMessage,
    SetMyCommands,
)
from aiogram.types import Update
from facts import HEALTHY_YEAR, SUING, SUING_PERSON, courts, detailed_courts, financials
from fakes import CUI, RISE, fake_bot, settings

from company_check import bot as app
from company_check import db, messages
from company_check.models import SourceResult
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


def tap(user_id, data, language="en", keyboard=None, chat_type="private"):
    shown = message_dict(user_id, "shown", chat_type=chat_type)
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
        return [r.text for r in self.session.requests if isinstance(r, (SendMessage, EditMessageText))]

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
def chat(deps, claude):
    claude.answers = [[RISE] for _ in range(20)]
    return Chat(deps)


async def until(done):
    """Wait for something that another task will do."""
    async with asyncio.timeout(5):
        while not done():  # noqa: ASYNC110 - there is no event to wait for
            await asyncio.sleep(0.01)


def stamped(chat, action) -> str:
    """The data of the button under the last brief."""
    return next(data for data in reversed(chat.buttons()) if data.startswith(f"{action}:"))


def assert_no_previews(requests):
    for request in requests:
        if isinstance(request, (SendMessage, EditMessageText)):
            assert request.link_preview_options.is_disabled, request
            assert request.parse_mode == "HTML", request


# --- Who may use the bot ---

_ATTEMPTS = ["/start", f"/check {CUI}", "/watches", str(CUI), "secret words"]
_BUTTONS = [f"{a}:{CUI}:en" for a in ("check", "pdf", "src", "remove")] + [
    f"watch:{CUI}:en:1",
    f"unwatch:{CUI}:en:1",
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
    assert len(edits) == 5  # one for each source, then the brief
    assert "ANAF company status: checked" in edits[0].text
    assert "EXEMPLU SRL" in edits[-1].text and TEXTS["en"]["report.disclaimer"] in edits[-1].text
    assert edits[-1].reply_markup
    *others, watch_button = chat.buttons()
    assert others == [f"details:{CUI}:en", f"pdf:{CUI}:en", f"src:{CUI}:en"]
    assert re.fullmatch(rf"watch:{CUI}:en:\d+", watch_button)
    assert_no_previews(chat.session.requests)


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

    assert chat.texts() == [TEXTS["en"][key]]
    assert not sources.calls


async def test_a_refused_company(chat, sources):
    sources.results["anaf_company"] = SourceResult(source="anaf_company", status="not_found", facts=[])

    await chat.say(str(CUI))

    assert chat.texts()[-1] == TEXTS["en"]["refusal.not_found"]


async def test_a_check_that_breaks_says_so(chat, monkeypatch, caplog):
    async def build_report(*args, **kwargs):
        raise OSError("secret words")

    monkeypatch.setattr(app, "build_report", build_report)

    await chat.say(str(CUI))
    await chat.say(str(CUI))

    assert chat.texts()[-1] == TEXTS["en"]["bot.failed"]
    assert "secret words" not in caplog.text


async def test_one_check_at_a_time_for_each_user(chat, sources):
    release = asyncio.Event()
    sources.behaviour["courts"] = release.wait
    first = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, str(CUI))))
    try:
        # A user who is not turned away waits for the first check, and this one for `release`.
        async with asyncio.timeout(5):
            # The three other sources each show their progress, which must not come later, among the answers below.
            await until(lambda: len(chat.texts()) == 4)

            await chat.say(str(CUI))
            assert chat.texts() == [TEXTS["en"]["bot.busy"]]

            # Another user is served while this check waits.
            await chat.say("/start", user_id=OTHER)
            assert chat.texts() == [TEXTS["en"]["bot.start"]]
    finally:
        release.set()
    await first
    await chat.say(str(CUI))
    assert TEXTS["en"]["bot.busy"] not in chat.texts()


async def test_a_cancelled_check_says_it_was_interrupted(chat, sources):
    sources.behaviour["courts"] = asyncio.Event().wait
    check = asyncio.create_task(chat.dispatcher.feed_update(chat.bot, message(USER, str(CUI))))
    await until(lambda: "courts" in sources.called())

    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check

    assert chat.texts()[-1] == TEXTS["en"]["bot.interrupted"]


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
    assert TEXTS["en"]["bot.failed"] not in chat.texts()


async def test_a_message_without_text_gets_the_hint(chat):
    update = message(USER, "x").model_dump(exclude_none=True, by_alias=True)
    del update["message"]["text"]

    await chat.feed(Update.model_validate(update))

    assert chat.texts() == [TEXTS["en"]["bot.hint"]]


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
    assert TEXTS["en"]["find.one"] in text and "ZARVON TRANS SRL" in text and "3 December 2026" in text
    assert "ONRC" in text and "CC BY 4.0" in text
    assert chat.buttons() == [f"check:{CUI}:en"]
    assert not sources.calls and await chat.stored() == 0

    # Also after a restart.
    chat.dispatcher = app.create_dispatcher(chat.deps)
    await chat.tap(f"check:{CUI}:en")

    assert "EXEMPLU SRL" in chat.texts()[-1]
    assert await chat.deps.pool.fetchval("SELECT used FROM daily_checks") == 1


async def test_another_legal_form_than_typed_is_confirmed_with_a_tap(chat, sources):
    await add_company(chat, CUI, "ZARVON SRL")

    await chat.say("Zarvon S.A.")

    assert "ZARVON SRL" in chat.texts()[0]
    assert chat.buttons() == [f"check:{CUI}:en"]
    assert not sources.calls


async def test_two_companies_are_a_choice_even_if_one_has_the_very_name(chat, sources):
    await add_company(chat, CUI, "ZARVON SRL")
    await add_company(chat, 1590082, "ZARVON TRANS SRL", struck_off=True)

    (reply,) = await chat.say("zarvon", language="ro")

    assert TEXTS["ro"]["find.choose"] in reply.text and TEXTS["ro"]["find.more"] not in reply.text
    labels = [row[0].text for row in reply.reply_markup.inline_keyboard]
    assert labels == [
        f"ZARVON SRL · {CUI} · J40/{CUI}/2000",
        "radiată · ZARVON TRANS SRL · 1590082 · J40/1590082/2000",
    ]
    assert chat.buttons() == [f"check:{CUI}:ro", "check:1590082:ro"]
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
    assert TEXTS["en"]["find.none"].format(date="3 December 2026") in text
    assert "sole traders" in text and "CUI" in text
    assert not chat.buttons() and not sources.calls


async def test_names_must_be_imported_first(chat, sources):
    await chat.say("zarvon")

    assert chat.texts() == [TEXTS["en"]["find.not_imported"]]
    await chat.say(str(CUI))
    assert "EXEMPLU SRL" in chat.texts()[-1]


async def test_a_search_that_fails_says_so_and_logs_only_the_kind(chat, monkeypatch, caplog):
    async def fail(pool, text):
        raise OSError(f"about {text}")

    monkeypatch.setattr(app, "find_companies", fail)

    await chat.say("secret words")

    assert chat.texts() == [TEXTS["en"]["bot.action_failed"]]
    assert "OSError" in caplog.text and "secret words" not in caplog.text


async def test_the_text_searched_for_is_not_logged(chat, caplog):
    caplog.set_level(logging.DEBUG)
    await add_company(chat, CUI, "ZARVON TRANS SRL")

    await chat.say("zarvon")
    await chat.say("secret words")

    assert not re.search("zarvon|secret", caplog.text, re.IGNORECASE)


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


async def test_the_sources_button(chat):
    await chat.say(str(CUI))

    await chat.tap(f"src:{CUI}:en")

    (text,) = chat.texts()
    assert "Matched by name." in text and TEXTS["en"]["report.disclaimer"] in text
    assert_no_previews(chat.session.requests)


@pytest.mark.parametrize(("lang", "title"), [("en", "Parties suing the company"), ("ro", "Părți care")])
async def test_the_details_button(chat, sources, caplog, lang, title):
    caplog.set_level(logging.DEBUG)
    sources.results["courts"] = detailed_courts()
    await chat.say(str(CUI))
    assert SUING_PERSON not in chat.texts()[-1]
    # The language is the button's, whatever the user's is now.
    stored = await db.fetch_report(chat.deps.pool, CUI, "en")
    await db.save_report(chat.deps.pool, CUI, lang, stored, chat.deps.now())
    sources.calls.clear()

    await chat.tap(f"details:{CUI}:{lang}")

    text = "\n".join(chat.texts())
    assert title in text and SUING_PERSON in text
    assert not sources.calls
    assert_no_previews(chat.session.requests)
    assert SUING not in caplog.text and SUING_PERSON not in caplog.text


@pytest.mark.parametrize("action", ["details", "pdf", "src", "watch"])
async def test_a_report_that_is_no_longer_stored(chat, sources, action):
    await chat.tap(f"{action}:{CUI}:en:0" if action == "watch" else f"{action}:{CUI}:en")

    assert chat.texts() == [TEXTS["en"]["bot.report_gone"]]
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

    assert chat.texts()[-1] == TEXTS["en"]["bot.action_failed"]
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
    assert chat.texts()[-1] == TEXTS["en"]["bot.failed"]
    await chat.tap(f"pdf:{CUI}:en")
    assert chat.texts()[-1] == TEXTS["en"]["bot.action_failed"]
    await chat.say("/watches")
    assert chat.texts() == [TEXTS["en"]["bot.action_failed"]]


@pytest.mark.parametrize("data", [f"check:{CUI}:en", f"pdf:{CUI}:en", "lang:0:ro"])
async def test_a_tap_that_cannot_be_answered_is_still_served(chat, data):
    await chat.say(str(CUI))
    chat.session.fail = lambda method: (
        TelegramNetworkError(method, "timeout") if isinstance(method, AnswerCallbackQuery) else None
    )

    requests = await chat.tap(data)

    assert len(requests) > 1
    assert TEXTS["en"]["bot.action_failed"] not in chat.texts()


async def test_a_list_that_fails_says_so(chat, monkeypatch):
    monkeypatch.setattr(db, "fetch_watches", broken)

    await chat.say("/watches")

    assert chat.texts() == [TEXTS["en"]["bot.action_failed"]]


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
    assert len(chat.session.of(EditMessageReplyMarkup)) == 1
    assert chat.buttons()[-1] == watch_data.replace("watch", "unwatch")
    assert chat.texts() == [TEXTS["en"]["bot.watching"].format(cui=f"<code>{CUI}</code>")]
    assert await db.is_watched(chat.deps.pool, USER, CUI)
    await chat.say(str(CUI))
    assert chat.buttons()[-1].startswith(f"unwatch:{CUI}:en:")

    await chat.say("/watches")
    (listing,) = chat.session.of(SendMessage)
    assert listing.text == TEXTS["en"]["bot.watches"]
    assert chat.buttons() == [f"remove:{CUI}:en"]
    assert "EXEMPLU SRL" in listing.reply_markup.inline_keyboard[0][0].text
    await chat.say("/watches", user_id=OTHER)
    assert chat.texts() == [TEXTS["en"]["bot.no_watches"]]

    await chat.tap(f"remove:{CUI}:en", keyboard=listing.reply_markup)
    assert chat.texts() == [TEXTS["en"]["bot.no_watches"]]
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

    brief, watching = chat.texts()
    assert "Net loss" in brief and "EXEMPLU SRL" in brief
    assert watching.startswith("Watching")
    assert "Net loss" in await watched_baseline(chat) or "net_loss" in await watched_baseline(chat)


async def test_watching_names_the_sources_that_are_incomplete(chat, sources):
    sources.results["courts"] = courts(partial=True)
    sources.results["registry"] = SourceResult(source="registry", status="failed", facts=[])
    await chat.say(str(CUI))

    await chat.tap(stamped(chat, "watch"))

    assert "court cases, trade registry statuses" in chat.texts()[-1]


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
        assert [command.command for command in request.commands] == ["start", "check", "watches"]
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

    assert chat.texts()[-1] == TEXTS["en"]["bot.interrupted"]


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
