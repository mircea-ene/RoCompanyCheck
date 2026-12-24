"""The Telegram bot: who may use it, its commands and buttons, and running it.

Nothing a user writes is logged, nor their name. Errors are logged by their kind only, because their messages
can quote what was sent.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramConflictError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.filters import Command, CommandObject
from aiogram.methods import GetUpdates
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)

from company_check import db, messages
from company_check.cui import InvalidCui, is_meant_as_cui, parse_cui
from company_check.find import InvalidName, find_companies
from company_check.graph import Deps, Progress, open_deps
from company_check.models import Report
from company_check.pdf import render_pdf
from company_check.presentation import BUCHAREST, source_line
from company_check.report import build_report, load_latest
from company_check.texts import TEXTS, Lang, printable
from company_check.watch import DETAILS, watch_forever

# A public company, offered on /start for a quick look.
_SAMPLE_CUI = 14399840
_COMMANDS = ("start", "check", "watches")
_WATCHES_PER_MESSAGE = 50
# How long running checks may take to finish on shutdown before they are cancelled.
_SHUTDOWN_SECONDS = 1

logger = logging.getLogger(__name__)


class PollingConflict(RuntimeError):
    """Another process is reading this bot's updates."""


class _Access(BaseMiddleware):
    """Lets through only allowed users in private chats. It stands before everything, for every kind of update."""

    def __init__(self, deps: Deps) -> None:
        self.deps = deps

    async def __call__(
        self, handler: Callable[[Update, dict[str, Any]], Awaitable[Any]], event: Update, data: dict[str, Any]
    ) -> Any:
        chat, user = data.get("event_chat"), data.get("event_from_user")
        # Groups and channels get no answer at all.
        if user is None or (chat is not None and chat.type != "private"):
            return None
        if user.id not in self.deps.settings.allowed_user_ids:
            await _refuse(data["bot"], event, user)
            return None
        data["lang"] = await self._lang(user)
        return await handler(event, data)

    async def _lang(self, user: User) -> Lang:
        """The language the user chose, or else Telegram's. The handlers say themselves what does not work."""
        try:
            chosen = await db.fetch_lang(self.deps.pool, user.id)
        except Exception as error:
            logger.error("a user's language could not be read: %s", type(error).__name__)
            chosen = None
        return chosen or _telegram_lang(user)


def _telegram_lang(user: User) -> Lang:
    return "ro" if (user.language_code or "").split("-")[0].lower() == "ro" else "en"


async def _refuse(bot: Bot, event: Update, user: User) -> None:
    """Tell someone who may not use the bot their ID, so that the owner can add it. Nothing is kept or logged."""
    # Both languages: theirs is not looked at.
    try:
        if event.callback_query:
            alert = f"Bot privat / Private bot.\nID: {user.id}"
            await bot.answer_callback_query(event.callback_query.id, alert, show_alert=True)
        elif asked := event.message or event.edited_message:
            lines = [TEXTS[lang]["bot.refused"].format(id=f"<code>{user.id}</code>") for lang in ("ro", "en")]
            await messages.send(bot, asked.chat.id, lines)
    except TelegramAPIError as error:
        logger.info("a refusal could not be sent: %s", type(error).__name__)


class _Conflicts(BaseRequestMiddleware):
    """Says clearly that the token is in use elsewhere, and gives up if polling never worked.

    `polled` is set once updates have been read.
    """

    def __init__(self, stop: Callable[[], Awaitable[None]]) -> None:
        self.polled = asyncio.Event()
        self.gave_up = False
        self._stop = stop
        self._stopping: asyncio.Task | None = None

    async def __call__(self, make_request, bot, method):
        if not isinstance(method, GetUpdates):
            return await make_request(bot, method)
        try:
            response = await make_request(bot, method)
        except TelegramConflictError:
            if self.polled.is_set():
                logger.error("another process uses this bot token: stop it, or updates are split between the two")
            elif not self.gave_up:
                self.gave_up = True
                logger.error("cannot start polling: another process uses this bot token, or a webhook is set")
                # Polling cannot be stopped from inside its own request.
                self._stopping = asyncio.create_task(self._stop())
            raise
        self.polled.set()
        return response


def _start_message(lang: Lang) -> tuple[str, InlineKeyboardMarkup]:
    other: Lang = "en" if lang == "ro" else "ro"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [messages.button(TEXTS[lang]["button.sample"], "check", _SAMPLE_CUI, lang)],
            [messages.button(TEXTS[other]["button.language"], "lang", 0, other)],
        ]
    )
    return TEXTS[lang]["bot.start"], keyboard


async def _edit(bot: Bot, message: Message, text: str, keyboard: InlineKeyboardMarkup | None = None) -> None:
    await bot.edit_message_text(
        text,
        chat_id=message.chat.id,
        message_id=message.message_id,
        parse_mode="HTML",
        link_preview_options=messages.NO_PREVIEW,
        reply_markup=keyboard,
    )


async def _replace(bot: Bot, message: Message, lines: list[str], keyboard: InlineKeyboardMarkup | None = None) -> None:
    """Put the lines where `message` is, or send them if it cannot be changed any more."""
    first, *rest = messages.split(lines)

    def edit() -> Awaitable[None]:
        return messages.retrying(lambda: _edit(bot, message, first, None if rest else keyboard))

    try:
        try:
            await edit()
        except (TelegramNetworkError, TelegramServerError):
            await edit()
    except (TelegramBadRequest, TelegramNetworkError, TelegramServerError) as error:
        # An edit that got through without an answer is "not modified" on the second try.
        if "message is not modified" not in error.message:
            await messages.send(bot, message.chat.id, lines, keyboard)
            return
    if rest:
        await messages.send(bot, message.chat.id, rest, keyboard)


class _Progress:
    """The one message of a running check, which grows as the sources finish."""

    def __init__(self, bot: Bot, message: Message, cui: int, lang: Lang) -> None:
        self.bot, self.message, self.lang = bot, message, lang
        self.lines = [TEXTS[lang]["bot.checking"].format(cui=f"<code>{cui}</code>")]
        self.paused_until = 0.0

    async def __call__(self, event: Progress) -> None:
        self.lines.append(source_line(event.source, event.status, self.lang))
        now = asyncio.get_running_loop().time()
        if now < self.paused_until:
            return
        try:
            await _edit(self.bot, self.message, "\n".join(self.lines))
        except TelegramRetryAfter as error:
            # Progress is not worth waiting for: the check goes on.
            self.paused_until = now + error.retry_after
        except TelegramAPIError as error:
            logger.info("progress could not be shown: %s", type(error).__name__)


class _Handlers:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        # The users with a check running.
        self.running: set[int] = set()

    async def start(self, message: Message, bot: Bot, lang: Lang) -> None:
        text, keyboard = _start_message(lang)
        await messages.send(bot, message.chat.id, [text], keyboard)

    async def check_command(self, message: Message, command: CommandObject, bot: Bot, lang: Lang) -> None:
        if not command.args:
            await messages.send(bot, message.chat.id, [TEXTS[lang]["bot.check_usage"]])
            return
        await self.check_or_find(bot, message.chat.id, command.args, lang)

    async def text(self, message: Message, bot: Bot, lang: Lang) -> None:
        # A command that reaches this is an unknown one.
        if message.text and not message.text.startswith("/"):
            await self.check_or_find(bot, message.chat.id, message.text, lang)
        else:
            await messages.send(bot, message.chat.id, [TEXTS[lang]["bot.hint"]])

    async def check_or_find(self, bot: Bot, user_id: int, text: str, lang: Lang) -> None:
        if is_meant_as_cui(text):
            await self.check_text(bot, user_id, text, lang)
        else:
            await self.find(bot, user_id, text, lang)

    async def find(self, bot: Bot, user_id: int, name: str, lang: Lang) -> None:
        """Check the only company with this name, or let the user choose among similar ones."""
        try:
            found = await find_companies(self.deps.pool, name)
        except InvalidName:
            await messages.send(bot, user_id, [TEXTS[lang]["find.length"]])
            return
        except Exception as error:
            await self._failed(bot, user_id, lang, error)
            return
        if found is None:
            await messages.send(bot, user_id, [TEXTS[lang]["find.not_imported"]])
        elif len(found.matches) == 1 and found.matches[0].same:
            await self.check(bot, user_id, found.matches[0].cui, lang)
        else:
            await messages.send(bot, user_id, messages.found_lines(found, lang), messages.found_keyboard(found, lang))

    async def check_text(self, bot: Bot, user_id: int, text: str, lang: Lang) -> None:
        try:
            cui = parse_cui(text)
        except InvalidCui as error:
            await messages.send(bot, user_id, [TEXTS[lang][f"cui.{error.reason}"]])
            return
        await self.check(bot, user_id, cui, lang)

    async def check(self, bot: Bot, user_id: int, cui: int, lang: Lang) -> None:
        """Check a company for a user. In a private chat the chat's ID is the user's."""
        if user_id in self.running:
            await messages.send(bot, user_id, [TEXTS[lang]["bot.busy"]])
            return
        # Before the first await, so that a second request cannot slip in.
        self.running.add(user_id)
        try:
            await self._check(bot, user_id, cui, lang)
        finally:
            self.running.discard(user_id)

    async def _check(self, bot: Bot, user_id: int, cui: int, lang: Lang) -> None:
        text = TEXTS[lang]["bot.checking"].format(cui=f"<code>{cui}</code>")
        message = await messages.retrying(
            lambda: bot.send_message(user_id, text, parse_mode="HTML", link_preview_options=messages.NO_PREVIEW)
        )
        keyboard = None
        try:
            outcome = await build_report(cui, lang, self.deps, _Progress(bot, message, cui, lang))
            if isinstance(outcome, Report):
                lines = messages.brief(outcome, lang)
                watched = await db.is_watched(self.deps.pool, user_id, cui)
                keyboard = messages.report_keyboard(cui, lang, watched, messages.stamp(outcome))
            else:
                lines = [TEXTS[lang][f"refusal.{outcome.reason}"]]
        except asyncio.CancelledError:
            # The bot is shutting down, and the request will not come again.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(_edit(bot, message, TEXTS[lang]["bot.interrupted"]), _SHUTDOWN_SECONDS)
            raise
        except Exception as error:
            logger.error("the check of %d failed: %s", cui, type(error).__name__)
            lines = [TEXTS[lang]["bot.failed"]]
        await _replace(bot, message, lines, keyboard)

    async def watches(self, message: Message, bot: Bot, lang: Lang) -> None:
        try:
            await self._list_watches(message, bot, lang)
        except Exception as error:
            await self._failed(bot, message.chat.id, lang, error)

    async def _failed(self, bot: Bot, user_id: int, lang: Lang, error: Exception) -> None:
        """Say that what was asked for did not happen."""
        logger.error("a request failed: %s", type(error).__name__)
        # If this cannot be sent either, there is nothing more to do.
        with contextlib.suppress(TelegramAPIError):
            await messages.send(bot, user_id, [TEXTS[lang]["bot.action_failed"]])

    async def _list_watches(self, message: Message, bot: Bot, lang: Lang) -> None:
        rows = await db.fetch_watches(self.deps.pool, message.chat.id)
        if not rows:
            await messages.send(bot, message.chat.id, [TEXTS[lang]["bot.no_watches"]])
            return
        buttons = []
        for row in rows:
            try:
                name = printable(Report.model_validate_json(row["baseline"]).company.name)[: messages.NAME_ON_BUTTON]
            except ValueError:
                name = "CUI"
            buttons.append([messages.button(f"✖ {name} · {row['cui']}", "remove", row["cui"], lang)])
        for start in range(0, len(buttons), _WATCHES_PER_MESSAGE):
            keyboard = InlineKeyboardMarkup(inline_keyboard=buttons[start : start + _WATCHES_PER_MESSAGE])
            await messages.send(bot, message.chat.id, [TEXTS[lang]["bot.watches"]], keyboard)

    async def button(self, query: CallbackQuery, bot: Bot) -> None:
        parsed = messages.parse_callback(query.data)
        if parsed is None:
            await query.answer()
            return
        action, cui, lang, shown = parsed
        user_id = query.from_user.id
        if action in ("unwatch", "remove"):
            await self._stop_watching(query, bot, action, cui, lang, shown)
            return
        # Answered first: Telegram waits only briefly, and an old button must still work.
        # The action goes on if answering fails: its result, or that it failed, still reaches the user.
        with contextlib.suppress(TelegramAPIError):
            await query.answer()

        try:
            match action:
                case "check":
                    await self.check(bot, user_id, cui, lang)
                case "lang":
                    await db.save_lang(self.deps.pool, user_id, lang)
                    if query.message:
                        text, keyboard = _start_message(lang)
                        await _replace(bot, query.message, [text], keyboard)
                case "details" | "pdf" | "src" | "watch":
                    await self._with_report(query, bot, action, cui, lang, shown)
        except Exception as error:
            await self._failed(bot, user_id, lang, error)

    async def _stop_watching(
        self, query: CallbackQuery, bot: Bot, action: str, cui: int, lang: Lang, shown: int
    ) -> None:
        """Remove a watch of the user who tapped, and say so only once it is gone."""
        try:
            await db.delete_watch(self.deps.pool, query.from_user.id, cui)
        except Exception as error:
            logger.error("a watch of %d could not be removed: %s", cui, type(error).__name__)
            with contextlib.suppress(TelegramAPIError):
                await query.answer(TEXTS[lang]["bot.action_failed"], show_alert=True)
            return
        with contextlib.suppress(TelegramAPIError):
            await query.answer(TEXTS[lang]["bot.stopped_watching"])
        if action == "remove":
            await self._remove_button(query, bot, lang)
        else:
            keyboard = messages.report_keyboard(cui, lang, watched=False, stamp=shown)
            await self._set_keyboard(query, bot, keyboard)

    async def _with_report(self, query: CallbackQuery, bot: Bot, action: str, cui: int, lang: Lang, shown: int) -> None:
        """The buttons that use the stored report. `shown` is the stamp of the report the button is under."""
        user_id = query.from_user.id
        if action == "watch" and await db.set_watch_lang(self.deps.pool, user_id, cui, lang):
            await self._set_keyboard(query, bot, messages.report_keyboard(cui, lang, watched=True, stamp=shown))
            await messages.send(bot, user_id, [TEXTS[lang]["bot.already_watching"].format(cui=f"<code>{cui}</code>")])
            return
        report = await load_latest(self.deps.pool, cui, lang)
        if report is None:
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[[messages.button(TEXTS[lang]["button.check_again"], "check", cui, lang)]]
            )
            await messages.send(bot, user_id, [TEXTS[lang]["bot.report_gone"]], keyboard)
        elif action == "details":
            await messages.send(bot, user_id, messages.details(report, lang))
        elif action == "src":
            await messages.send(bot, user_id, messages.sources_view(report, lang))
        elif action == "watch":
            await self._watch(query, bot, report, lang, shown)
        else:
            data = await asyncio.to_thread(render_pdf, report, lang)
            name = f"{cui}_{report.created_at.astimezone(BUCHAREST).date().isoformat()}.pdf"
            await messages.retrying(lambda: bot.send_document(user_id, BufferedInputFile(data, name)))

    async def _watch(self, query: CallbackQuery, bot: Bot, report: Report, lang: Lang, shown: int) -> None:
        """Start watching from a report that the user has seen."""
        user_id, cui = query.from_user.id, report.company.cui
        keyboard = messages.report_keyboard(cui, lang, watched=True, stamp=messages.stamp(report))
        if messages.stamp(report) != shown:
            # The stored report is not the one the button was under, so the user sees it first.
            await messages.send(bot, user_id, messages.brief(report, lang), keyboard)
        await db.save_watch(
            self.deps.pool, user_id, cui, lang, report.model_dump_json(exclude=DETAILS), self.deps.now()
        )
        if messages.stamp(report) == shown:
            await self._set_keyboard(query, bot, keyboard)
        lines = [TEXTS[lang]["bot.watching"].format(cui=f"<code>{cui}</code>")]
        incomplete = [r.source for r in report.results if r.partial or r.status == "failed"]
        if incomplete:
            sources = ", ".join(TEXTS[lang][f"source.{source}"] for source in incomplete)
            lines.append(TEXTS[lang]["bot.watching_incomplete"].format(sources=sources))
        await messages.send(bot, user_id, lines)

    async def _set_keyboard(self, query: CallbackQuery, bot: Bot, keyboard: InlineKeyboardMarkup | None) -> None:
        if query.message is None:
            return
        # The message may be too old to change, or already as wanted. The buttons are not worth failing over.
        with contextlib.suppress(TelegramAPIError):
            await bot.edit_message_reply_markup(
                chat_id=query.message.chat.id, message_id=query.message.message_id, reply_markup=keyboard
            )

    async def _remove_button(self, query: CallbackQuery, bot: Bot, lang: Lang) -> None:
        """Take the removed watch off the list it was tapped in."""
        markup = getattr(query.message, "reply_markup", None)
        if markup is None:
            return
        rows = [row for row in markup.inline_keyboard if row[0].callback_data != query.data]
        if rows:
            await self._set_keyboard(query, bot, InlineKeyboardMarkup(inline_keyboard=rows))
        else:
            with contextlib.suppress(TelegramAPIError):
                await _edit(bot, query.message, TEXTS[lang]["bot.no_watches"])


async def _log_error(event: ErrorEvent) -> bool:
    logger.error("an update could not be handled: %s", type(event.exception).__name__)
    return True


def create_dispatcher(deps: Deps) -> Dispatcher:
    # No conversation state is kept, so that nothing is stored for someone who is refused.
    dispatcher = Dispatcher(disable_fsm=True)
    dispatcher.update.outer_middleware(_Access(deps))
    handlers = _Handlers(deps)
    dispatcher.message.register(handlers.start, Command("start"))
    dispatcher.message.register(handlers.check_command, Command("check"))
    dispatcher.message.register(handlers.watches, Command("watches"))
    dispatcher.message.register(handlers.text, F.chat)
    dispatcher.callback_query.register(handlers.button)
    dispatcher.errors.register(_log_error)
    return dispatcher


async def register_commands(bot: Bot) -> None:
    """Show the commands in Telegram's menu, in Romanian to those who use Telegram in Romanian."""
    for lang, language_code in (("en", None), ("ro", "ro")):
        commands = [BotCommand(command=name, description=TEXTS[lang][f"command.{name}"]) for name in _COMMANDS]
        await bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats(), language_code=language_code)


async def serve(deps: Deps, bot: Bot) -> None:
    """Answer updates and watch companies until SIGINT or SIGTERM.

    Updates that arrived while the bot was not running are handled too. A check still running at the end is
    cancelled, and its user is told to ask again.
    """
    dispatcher = create_dispatcher(deps)
    conflicts = _Conflicts(dispatcher.stop_polling)
    bot.session.middleware(conflicts)
    await register_commands(bot)
    if not deps.settings.allowed_user_ids:
        logger.warning("ALLOWED_USER_IDS is empty: nobody can use the bot")

    async def watch_once_polling() -> None:
        # A second process with the same token gives up before this, and so checks nothing and sends no alerts.
        await conflicts.polled.wait()
        await watch_forever(bot, deps)

    scheduler = asyncio.create_task(watch_once_polling())
    try:
        await dispatcher.start_polling(bot, tasks_shutdown_timeout=_SHUTDOWN_SECONDS, close_bot_session=False)
    finally:
        scheduler.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await scheduler
    if conflicts.gave_up:
        raise PollingConflict


async def run_bot() -> None:
    async with open_deps() as deps, Bot(deps.settings.telegram_bot_token.get_secret_value()) as bot:
        await serve(deps, bot)
