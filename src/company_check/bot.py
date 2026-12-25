"""The Telegram bot: who may use it, its commands and buttons, and running it.

Nothing a user writes is logged, nor their name. Errors are logged by their kind only, because their messages
can quote what was sent.
"""

import asyncio
import contextlib
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from itertools import count
from typing import Any, NamedTuple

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
    MaybeInaccessibleMessageUnion,
    Message,
    Update,
    User,
)

from company_check import compare, db, messages, views
from company_check.cui import InvalidCui, is_meant_as_cui, parse_cui
from company_check.find import InvalidName, find_companies
from company_check.graph import Deps, Progress, open_deps
from company_check.logs import kind_of
from company_check.messages import Button
from company_check.models import WATCHED_SOURCES, Refusal, Report
from company_check.pdf import render_pdf
from company_check.presentation import BUCHAREST, source_line
from company_check.report import build_report, load_latest
from company_check.texts import TEXTS, Lang, printable
from company_check.updates import update_forever
from company_check.watch import first_baseline, watch_forever

# How long the other company is waited for after the compare button.
_COMPARE_WAIT = timedelta(minutes=10)
# A public company, offered on /start for a quick look.
_SAMPLE_CUI = 14399840
_COMMANDS = ("start", "check", "compare", "watches")
_WATCHES_PER_MESSAGE = 50
# How many messages with a report the bot remembers what is open in. Of an older one the button that is tapped says it.
_REMEMBERED_MESSAGES = 500
# How long running checks may take to finish on shutdown before they are cancelled.
_SHUTDOWN_SECONDS = 1
# How long the final report waits for the edit of the preliminary one, before it is sent as a new message.
_PRELIMINARY_EDIT_SECONDS = 5

logger = logging.getLogger(__name__)


class PollingConflict(RuntimeError):
    """Another process is reading this bot's updates."""


class _Access(BaseMiddleware):
    """Lets through only allowed users in private chats. It stands before everything, for every kind of update."""

    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        self.arrivals = count(1)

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
        # Taken before anything is waited for: updates are handled side by side, and one can overtake another.
        data["arrival"] = next(self.arrivals)
        data["lang"] = await self._lang(user)
        return await handler(event, data)

    async def _lang(self, user: User) -> Lang:
        """The language the user chose, or else Telegram's. The handlers say themselves what does not work."""
        try:
            chosen = await db.fetch_lang(self.deps.pool, user.id)
        except Exception as error:
            logger.error("a user's language could not be read: %s", kind_of(error))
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
        logger.info("a refusal could not be sent: %s", kind_of(error))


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


async def _edit(
    bot: Bot, message: MaybeInaccessibleMessageUnion, text: str, keyboard: InlineKeyboardMarkup | None = None
) -> None:
    if isinstance(text, messages.Rich):
        await bot.edit_message_text(
            rich_message=text.content(),
            chat_id=message.chat.id,
            message_id=message.message_id,
            reply_markup=keyboard,
        )
        return
    await bot.edit_message_text(
        text,
        chat_id=message.chat.id,
        message_id=message.message_id,
        parse_mode="HTML",
        link_preview_options=messages.NO_PREVIEW,
        reply_markup=keyboard,
    )


async def _replace(
    bot: Bot, message: MaybeInaccessibleMessageUnion, lines: list[str], keyboard: InlineKeyboardMarkup | None = None
) -> MaybeInaccessibleMessageUnion:
    """Put the lines where `message` is, or send them if it cannot be changed. Return the message with the buttons."""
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
            return await messages.send(bot, message.chat.id, lines, keyboard)
    return await messages.send(bot, message.chat.id, rest, keyboard) if rest else message


class _Progress:
    """The one message of a running check, which grows as the sources finish."""

    def __init__(self, bot: Bot, message: Message, cui: int, lang: Lang) -> None:
        self.bot, self.message, self.lang = bot, message, lang
        self.lines = [TEXTS[lang]["bot.checking"].format(cui=f"<code>{cui}</code>"), ""]
        self.paused_until = 0.0
        self.preliminary = False
        # The edit that shows the preliminary report, once it is sent.
        self.edit: asyncio.Task | None = None

    async def show_preliminary(self, report: Report) -> None:
        """Put the report without the slow source where the progress is. Only by editing: it has no buttons."""
        if asyncio.get_running_loop().time() < self.paused_until:
            return
        self.preliminary = True
        first, *rest = messages.split(views.view(report, "brief", self.lang))
        if rest:
            return
        self.edit = asyncio.create_task(self._edit_preliminary(first))
        # Cancelling this call must not cancel the edit: Telegram may still apply one that has been sent.
        await asyncio.shield(self.edit)

    async def _edit_preliminary(self, text: str) -> bool:
        """Show the text. Say whether Telegram may still apply it later: it did not say what became of it."""
        # Caught here: when the check no longer waits for this edit, nobody else is left to log it by its kind.
        try:
            await _edit(self.bot, self.message, text)
        except Exception as error:
            logger.warning("the preliminary report could not be shown: %s", kind_of(error))
            return isinstance(error, (TelegramNetworkError, TelegramServerError))
        return False

    async def __call__(self, event: Progress) -> None:
        self.lines.append(f"• {source_line(event.source, event.status, self.lang, event.older)}")
        if not self.preliminary:
            await self.show("\n".join(self.lines))

    async def show(self, text: str) -> None:
        """Change the message, unless Telegram has asked to wait."""
        now = asyncio.get_running_loop().time()
        if now < self.paused_until:
            return
        try:
            await _edit(self.bot, self.message, text)
        except TelegramRetryAfter as error:
            # Progress is not worth waiting for: the check goes on.
            self.paused_until = now + error.retry_after
        except TelegramAPIError as error:
            logger.info("progress could not be shown: %s", kind_of(error))


async def _may_still_apply(edit: asyncio.Task, seconds: float) -> bool:
    """Whether the edit of the preliminary report could still cover a later one, after waiting at most this long for it.

    The wait does not cancel it.
    """
    done, _ = await asyncio.wait([edit], timeout=seconds)
    return not done or edit.result()


async def _send_anew(
    bot: Bot, chat_id: int, lines: list[str], keyboard: InlineKeyboardMarkup | None
) -> MaybeInaccessibleMessageUnion:
    """Send the lines as a new message, trying again as `_replace` does."""
    try:
        return await messages.send(bot, chat_id, lines, keyboard)
    except (TelegramNetworkError, TelegramServerError):
        return await messages.send(bot, chat_id, lines, keyboard)


async def _say_interrupted(
    bot: Bot,
    message: MaybeInaccessibleMessageUnion,
    edit: asyncio.Task | None,
    keyboard: InlineKeyboardMarkup | None,
    lang: Lang,
    seconds: float,
) -> None:
    """Where the progress is, or in a new message if an edit of the preliminary report could still cover it."""
    text = messages.notice(TEXTS[lang]["bot.interrupted"])

    async def say() -> None:
        if edit and await _may_still_apply(edit, seconds / 2):
            await messages.send(bot, message.chat.id, [text], keyboard)
        else:
            await _edit(bot, message, text, keyboard)

    with contextlib.suppress(Exception):
        await asyncio.wait_for(say(), seconds)


async def _send_final(
    bot: Bot,
    message: MaybeInaccessibleMessageUnion,
    edit: asyncio.Task | None,
    lines: list[str],
    keyboard: InlineKeyboardMarkup | None,
    before: InlineKeyboardMarkup | None,
    lang: Lang,
) -> MaybeInaccessibleMessageUnion:
    """Put the outcome of a check where its progress is, or in a new message if the preliminary report could cover it.

    Return the message that shows it. `before`: the keyboard to leave if the bot stops and the outcome cannot be sent.
    If this does not return, the edit of the preliminary report is cancelled.
    """
    try:
        try:
            late = edit is not None and await _may_still_apply(edit, _PRELIMINARY_EDIT_SECONDS)
        except asyncio.CancelledError:
            # The bot is shutting down during the wait. The report is there, so it is sent rather than called off.
            half = _SHUTDOWN_SECONDS / 2
            try:
                await asyncio.wait_for(_send_anew(bot, message.chat.id, lines, keyboard), half)
            except Exception as error:
                logger.info("a report could not be sent while stopping: %s", kind_of(error))
                await _say_interrupted(bot, message, edit, before, lang, half)
            raise
        if late:
            return await _send_anew(bot, message.chat.id, lines, keyboard)
        return await _replace(bot, message, lines, keyboard)
    except BaseException:
        if edit:
            edit.cancel()
        raise


class _Choices(NamedTuple):
    """A list of companies found by name, as it was shown."""

    text: str
    keyboard: InlineKeyboardMarkup


# What is open in a message that shows the list, and no report.
_LIST = "list"


class _Wait:
    """That a user pressed the compare button. Kept in memory only."""

    def __init__(self, cui: int, lang: Lang, since: datetime) -> None:
        self.cui, self.lang, self.since = cui, lang, since
        # A text has come, so the next one is an ordinary message.
        self.answered = False
        # The message with the list of companies of the name that was the answer.
        self.listed: int | None = None


def _mistyped(number: str, lang: Lang) -> str:
    return messages.notice(TEXTS[lang]["bot.compare_check_digit"].format(cui=f"<code>{number}</code>"))


def _comparing(cuis: list[int], number: int, lang: Lang) -> str:
    cui = f"<code>{cuis[number]}</code>"
    return TEXTS[lang]["bot.comparing"].format(number=number + 1, count=len(cuis), cui=cui)


async def _no_progress(event: Progress) -> None:
    """A comparison says only which company is being checked."""


class _Opened:
    """What is open in a message with a report. Changed only by who holds the lock, together with the message."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        # "": not known, because nothing was opened since the bot started.
        self.section = ""
        # The number of the last tap on a section.
        self.last_tap = 0
        # The list that the company was picked from in this message. Lost when the bot stops.
        self.choices: _Choices | None = None


class _Handlers:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        self.opened: OrderedDict[tuple[int, int], _Opened] = OrderedDict()
        # The users with a check running.
        self.running: set[int] = set()
        # The users whose other company is waited for.
        self.waiting: dict[int, _Wait] = {}

    async def start(self, message: Message, bot: Bot, lang: Lang) -> None:
        self.waiting.pop(message.chat.id, None)
        text, keyboard = _start_message(lang)
        await messages.send(bot, message.chat.id, [text], keyboard)

    async def check_command(self, message: Message, command: CommandObject, bot: Bot, lang: Lang) -> None:
        self.waiting.pop(message.chat.id, None)
        if not command.args:
            await messages.send(bot, message.chat.id, [messages.notice(TEXTS[lang]["bot.check_usage"], "ℹ️")])
            return
        await self.check_or_find(bot, message.chat.id, command.args, lang)

    async def compare_command(self, message: Message, command: CommandObject, bot: Bot, lang: Lang) -> None:
        self.waiting.pop(message.chat.id, None)
        cuis = compare.cuis_in(command.args or "")
        if cuis is None and (number := compare.mistyped_in(command.args or "")):
            await messages.send(bot, message.chat.id, [_mistyped(number, lang)])
            return
        if cuis is None or len(cuis) < 2:
            await messages.send(bot, message.chat.id, [messages.notice(TEXTS[lang]["bot.compare_usage"], "ℹ️")])
            return
        await self.compare_companies(bot, message.chat.id, cuis, lang)

    async def text(self, message: Message, bot: Bot, lang: Lang) -> None:
        user_id, text = message.chat.id, message.text
        # What is not text answers nothing and ends nothing.
        if text and not text.startswith("/"):
            wait = self.waiting.get(user_id)
            if wait and not wait.answered and self._waits(wait):
                await self._answer(bot, user_id, text, wait)
                return
            self.waiting.pop(user_id, None)
            if cuis := compare.companies_in(text):
                await self.compare_companies(bot, user_id, cuis, lang)
            elif number := compare.mistyped_among(text):
                await messages.send(bot, user_id, [_mistyped(number, lang)])
            else:
                await self.check_or_find(bot, user_id, text, lang)
        else:
            # A command that reaches this is an unknown one.
            if text:
                self.waiting.pop(user_id, None)
            await messages.send(bot, user_id, [messages.notice(TEXTS[lang]["bot.hint"], "ℹ️")])

    def _waits(self, wait: _Wait) -> bool:
        return self.deps.now() - wait.since <= _COMPARE_WAIT

    def _still_waits(self, user_id: int, wait: _Wait | None) -> list[str]:
        """Keep the wait after an answer that names no company, and return what says so. Empty: the wait has ended."""
        if wait is None or self.waiting.get(user_id) is not wait or not self._waits(wait):
            return []
        wait.answered = False
        return ["", TEXTS[wait.lang]["bot.compare_still"]]

    async def _no_company(self, bot: Bot, user_id: int, reply: str, wait: _Wait) -> None:
        await messages.send(bot, user_id, [reply, *self._still_waits(user_id, wait)])

    async def _answer(self, bot: Bot, user_id: int, text: str, wait: _Wait) -> None:
        """Take the text as the other company, or companies, to compare with."""
        # Before the first await: another message is not the answer.
        wait.answered = True
        try:
            cuis = compare.companies_in(text)
            if cuis is None and (number := compare.mistyped_among(text)):
                await self._no_company(bot, user_id, _mistyped(number, wait.lang), wait)
                return
            if cuis is None and is_meant_as_cui(text):
                try:
                    cuis = [parse_cui(text)]
                except InvalidCui as error:
                    await self._no_company(bot, user_id, messages.notice(TEXTS[wait.lang][f"cui.{error.reason}"]), wait)
                    return
            if cuis is None:
                found = await self._search(bot, user_id, text, wait.lang, wait)
                if isinstance(found, int):
                    cuis = [found]
                else:
                    # Unless something has ended the wait in the meantime.
                    if found and self.waiting.get(user_id) is wait:
                        wait.listed, wait.since = found.message_id, self.deps.now()
                    return
            cuis = list(dict.fromkeys([wait.cui, *cuis]))
            if len(cuis) > compare.MOST:
                many = messages.notice(TEXTS[wait.lang]["bot.compare_many"], "ℹ️")
                await self._no_company(bot, user_id, many, wait)
                return
            # A comparison that cannot start now leaves the wait, for another answer.
            if len(cuis) > 1 and user_id in self.running:
                wait.answered = False
            await self.compare_companies(bot, user_id, cuis, wait.lang)
        finally:
            if wait.answered and wait.listed is None and self.waiting.get(user_id) is wait:
                del self.waiting[user_id]

    async def check_or_find(self, bot: Bot, user_id: int, text: str, lang: Lang) -> None:
        if is_meant_as_cui(text):
            await self.check_text(bot, user_id, text, lang)
        else:
            await self.find(bot, user_id, text, lang)

    async def find(self, bot: Bot, user_id: int, name: str, lang: Lang) -> None:
        """Check the only company with this name, or let the user choose among similar ones."""
        found = await self._search(bot, user_id, name, lang)
        if isinstance(found, int):
            await self.check(bot, user_id, found, lang)

    async def _search(
        self, bot: Bot, user_id: int, name: str, lang: Lang, wait: _Wait | None = None
    ) -> int | Message | None:
        """The CUI of the only company with this name. Otherwise say what was found, and return the list if sent.

        `wait`: that of the compare button, if the name is its answer.
        """
        try:
            found = await find_companies(self.deps.pool, name)
        except InvalidName:
            short = messages.notice(TEXTS[lang]["find.length"], "ℹ️")
            await messages.send(bot, user_id, [short, *self._still_waits(user_id, wait)])
            return None
        except Exception as error:
            await self._failed(bot, user_id, lang, error, self._still_waits(user_id, wait))
            return None
        if found is None:
            missing = messages.notice(TEXTS[lang]["find.not_imported"])
            await messages.send(bot, user_id, [missing, *self._still_waits(user_id, wait)])
        elif len(found.matches) == 1 and found.matches[0].same:
            return found.matches[0].cui
        else:
            lines = messages.found_lines(found, lang, self.deps.today())
            if not found.matches:
                lines += self._still_waits(user_id, wait)
            sent = await messages.send(bot, user_id, lines, messages.found_keyboard(found, lang))
            return sent if found.matches else None
        return None

    async def check_text(self, bot: Bot, user_id: int, text: str, lang: Lang) -> None:
        try:
            cui = parse_cui(text)
        except InvalidCui as error:
            await messages.send(bot, user_id, [messages.notice(TEXTS[lang][f"cui.{error.reason}"])])
            return
        await self.check(bot, user_id, cui, lang)

    async def check(
        self, bot: Bot, user_id: int, cui: int, lang: Lang, listed: MaybeInaccessibleMessageUnion | None = None
    ) -> None:
        """Check a company for a user. In a private chat the chat's ID is the user's.

        `listed`: the message with the list it was picked from, which the report replaces.
        """
        edit = await self._alone(bot, user_id, lang, lambda: self._check(bot, user_id, cui, lang, listed))
        # An edit of the preliminary report that is still running. Waited for here, so that stopping the bot ends it.
        if edit:
            await edit

    async def _alone[T](self, bot: Bot, user_id: int, lang: Lang, run: Callable[[], Awaitable[T]]) -> T | None:
        """Run it unless a check of this user is running, which is then said."""
        if user_id in self.running:
            await messages.send(bot, user_id, [messages.notice(TEXTS[lang]["bot.busy"], "⏳")])
            return None
        # Before the first await, so that a second request cannot slip in.
        self.running.add(user_id)
        try:
            return await run()
        finally:
            self.running.discard(user_id)

    async def compare_companies(
        self,
        bot: Bot,
        user_id: int,
        cuis: list[int],
        lang: Lang,
        listed: MaybeInaccessibleMessageUnion | None = None,
    ) -> None:
        """Compare these companies, each given once. One alone is checked as usual."""
        if len(cuis) > compare.MOST:
            await messages.send(bot, user_id, [messages.notice(TEXTS[lang]["bot.compare_many"], "ℹ️")])
        elif len(cuis) == 1:
            await self.check(bot, user_id, cuis[0], lang, listed)
        else:
            await self._alone(bot, user_id, lang, lambda: self._compare(bot, user_id, cuis, lang, listed))

    async def _compare(
        self, bot: Bot, user_id: int, cuis: list[int], lang: Lang, listed: MaybeInaccessibleMessageUnion | None
    ) -> None:
        """Check the companies one after the other, and put the table where the progress is."""
        choices = self._opened(listed).choices if listed else None
        message = await self._start_check(bot, user_id, _comparing(cuis, 0, lang), listed)
        progress = _Progress(bot, message, cuis[0], lang)
        # If there is no table, the buttons of the list let the user try again or choose another company.
        before = choices and choices.keyboard
        table, keyboard = None, None
        try:
            outcomes: list[tuple[int, Report | Refusal | None]] = []
            for number, cui in enumerate(cuis):
                if number:
                    await progress.show(_comparing(cuis, number, lang))
                try:
                    outcomes.append((cui, await build_report(cui, lang, self.deps, _no_progress)))
                except Exception as error:
                    logger.error("the check of %d failed: %s", cui, kind_of(error))
                    outcomes.append((cui, None))
            table = compare.table(outcomes, lang, clean=messages.inert)
            lines = [messages.comparison(table, lang)]
            keyboard = messages.comparison_keyboard(table, lang)
        except asyncio.CancelledError:
            await _say_interrupted(bot, message, None, before, lang, _SHUTDOWN_SECONDS)
            raise
        except Exception as error:
            logger.error("a comparison failed: %s", kind_of(error))
            lines, keyboard = [messages.notice(TEXTS[lang]["bot.failed"])], before
        try:
            shown = await _send_final(bot, message, None, lines, keyboard, before, lang)
            if table is None and choices:
                opened = self._opened(shown)
                opened.section, opened.choices = _LIST, choices
        except TelegramBadRequest as error:
            if table is None:
                raise
            # The checks are paid for: what Telegram refuses as a table is sent as text.
            logger.warning("a comparison could not be shown as a table: %s", kind_of(error))
            await _send_final(bot, message, None, messages.comparison_lines(table, lang), keyboard, before, lang)

    async def _start_check(
        self, bot: Bot, user_id: int, text: str, listed: MaybeInaccessibleMessageUnion | None
    ) -> MaybeInaccessibleMessageUnion:
        """Say that the check runs, in the place of the list if it can be changed. Return the message that says it."""
        if listed:
            try:
                await messages.retrying(lambda: _edit(bot, listed, text))
                return listed
            except (TelegramBadRequest, TelegramNetworkError, TelegramServerError) as error:
                logger.info("a list could not be replaced: %s", kind_of(error))
        return await messages.retrying(
            lambda: bot.send_message(user_id, text, parse_mode="HTML", link_preview_options=messages.NO_PREVIEW)
        )

    async def _check(
        self, bot: Bot, user_id: int, cui: int, lang: Lang, listed: MaybeInaccessibleMessageUnion | None
    ) -> asyncio.Task | None:
        """Run the check and show its outcome. Return the edit of the preliminary report, if one was sent."""
        choices = self._opened(listed).choices if listed else None
        text = TEXTS[lang]["bot.checking"].format(cui=f"<code>{cui}</code>")
        message = await self._start_check(bot, user_id, text, listed)
        progress = _Progress(bot, message, cui, lang)
        # If there is no report, the buttons of the list let the user try again or choose another company.
        before = choices and choices.keyboard
        keyboard, section = before, _LIST if choices else ""
        try:
            outcome = await build_report(cui, lang, self.deps, progress, on_preliminary=progress.show_preliminary)
            if isinstance(outcome, Report):
                lines = views.view(outcome, "brief", lang)
                watched = await db.is_watched(self.deps.pool, user_id, cui)
                keyboard = views.keyboard(outcome, lang, watched, chosen=choices is not None)
                section = "brief"
            else:
                lines = [messages.notice(TEXTS[lang][f"refusal.{outcome.reason}"])]
        except asyncio.CancelledError:
            # The bot is shutting down, and the request will not come again.
            await _say_interrupted(bot, message, progress.edit, before, lang, _SHUTDOWN_SECONDS)
            if progress.edit:
                progress.edit.cancel()
            raise
        except Exception as error:
            logger.error("the check of %d failed: %s", cui, kind_of(error))
            lines = [messages.notice(TEXTS[lang]["bot.failed"])]
        opened = self._opened(await _send_final(bot, message, progress.edit, lines, keyboard, before, lang))
        opened.section, opened.choices = section, choices
        return progress.edit

    async def watches(self, message: Message, bot: Bot, lang: Lang) -> None:
        self.waiting.pop(message.chat.id, None)
        try:
            await self._list_watches(message, bot, lang)
        except Exception as error:
            await self._failed(bot, message.chat.id, lang, error)

    async def _failed(self, bot: Bot, user_id: int, lang: Lang, error: Exception, more: Sequence[str] = ()) -> None:
        """Say that what was asked for did not happen."""
        logger.error("a request failed: %s", kind_of(error))
        # If this cannot be sent either, there is nothing more to do.
        with contextlib.suppress(TelegramAPIError):
            await messages.send(bot, user_id, [messages.notice(TEXTS[lang]["bot.action_failed"]), *more])

    async def _list_watches(self, message: Message, bot: Bot, lang: Lang) -> None:
        rows = await db.fetch_watches(self.deps.pool, message.chat.id)
        if not rows:
            await messages.send(bot, message.chat.id, [messages.notice(TEXTS[lang]["bot.no_watches"], "🔔")])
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
            await messages.send(bot, message.chat.id, [messages.notice(TEXTS[lang]["bot.watches"], "🔔")], keyboard)

    async def button(self, query: CallbackQuery, bot: Bot, arrival: int) -> None:
        button = messages.parse_callback(query.data)
        if button is None:
            await query.answer()
            return
        user_id, lang = query.from_user.id, button.lang
        # A button ends the wait for the other company, but for a choice from the list that was its answer.
        wait, message = self.waiting.get(user_id), query.message
        choice = None
        if (
            button.action == "pick"
            and wait
            and message
            and wait.listed == message.message_id
            and self._waits(wait)
            and wait.cui != button.cui
        ):
            choice = wait
        else:
            self.waiting.pop(user_id, None)
        asked = None
        if button.action == "compare":
            # Before the first await, so that the answer cannot overtake it.
            asked = self.waiting[user_id] = _Wait(button.cui, lang, self.deps.now())
        if button.action in ("unwatch", "remove"):
            await self._stop_watching(query, bot, button)
            return
        # Answered first: Telegram waits only briefly, and an old button must still work.
        # The action goes on if answering fails: its result, or that it failed, still reaches the user.
        with contextlib.suppress(TelegramAPIError):
            await query.answer()

        try:
            match button.action:
                case "check":
                    await self.check(bot, user_id, button.cui, lang)
                case "pick":
                    await self._pick(query, bot, button, choice)
                case "compare":
                    text = TEXTS[lang]["bot.compare_ask"].format(cui=f"<code>{button.cui}</code>")
                    try:
                        await messages.send(bot, user_id, [text])
                    except Exception:
                        # Without the question nobody knows that an answer is waited for.
                        if self.waiting.get(user_id) is asked:
                            del self.waiting[user_id]
                        raise
                case "list":
                    await self._show_list(query, bot, lang, arrival)
                case "lang":
                    await db.save_lang(self.deps.pool, user_id, lang)
                    if query.message:
                        text, keyboard = _start_message(lang)
                        await _replace(bot, query.message, [text], keyboard)
                case "open":
                    await self._open(query, bot, button, button.section, arrival)
                # The buttons of an earlier version of the code.
                case "details":
                    await self._open(query, bot, button, "finances", arrival)
                case "src":
                    await self._open(query, bot, button, "sources", arrival)
                case "report" | "pdf" | "watch":
                    await self._with_report(query, bot, button)
        except Exception as error:
            await self._failed(bot, user_id, lang, error)

    async def _pick(self, query: CallbackQuery, bot: Bot, button: Button, wait: _Wait | None) -> None:
        """Check the company chosen from a list, or compare with it.

        `wait`: that of the compare button, if the list was its answer.
        """
        user_id = query.from_user.id
        # Unless something has ended the wait since the tap.
        if wait and self.waiting.get(user_id) is wait:
            # A comparison that cannot start now leaves the wait, for another tap.
            if user_id not in self.running:
                del self.waiting[user_id]
            # Keeps the list, which the comparison replaces, to bring it back if there is no table.
            self._picked_from(query)
            await self.compare_companies(bot, user_id, [wait.cui, button.cui], wait.lang, query.message)
        else:
            await self.check(bot, user_id, button.cui, button.lang, self._picked_from(query))

    # --- What a message with a report shows ---

    def _opened(self, message: MaybeInaccessibleMessageUnion) -> _Opened:
        key = (message.chat.id, message.message_id)
        opened = self.opened.setdefault(key, _Opened())
        self.opened.move_to_end(key)
        if len(self.opened) > _REMEMBERED_MESSAGES:
            self.opened.popitem(last=False)
        return opened

    def _picked_from(self, query: CallbackQuery) -> MaybeInaccessibleMessageUnion | None:
        """The message with the list, once the list is kept. None: it is too old for Telegram to say what it shows."""
        message = query.message
        if message is None:
            return None
        opened = self._opened(message)
        if opened.choices is None:
            keyboard = getattr(message, "reply_markup", None)
            if keyboard is None or not any(
                b.callback_data == query.data for row in keyboard.inline_keyboard for b in row
            ):
                return None
            opened.choices = _Choices(message.html_text, keyboard)
        return message

    async def _show_list(self, query: CallbackQuery, bot: Bot, lang: Lang, arrival: int) -> None:
        """Bring back the list that the company was picked from."""
        opened = self._opened(query.message) if query.message else None
        if opened is None or opened.choices is None:
            await messages.send(bot, query.from_user.id, [messages.notice(TEXTS[lang]["bot.list_gone"], "ℹ️")])
            return
        opened.last_tap = max(opened.last_tap, arrival)
        async with opened.lock:
            if arrival != opened.last_tap:
                return
            choices = opened.choices
            shown = self._opened(await _replace(bot, query.message, [choices.text], choices.keyboard))
            shown.section, shown.choices = _LIST, choices

    async def _keyboard(
        self, user_id: int, report: Report, lang: Lang, section: str = "brief", chosen: bool = False
    ) -> InlineKeyboardMarkup:
        watched = await db.is_watched(self.deps.pool, user_id, report.company.cui)
        return views.keyboard(report, lang, watched, section, chosen)

    async def _open(self, query: CallbackQuery, bot: Bot, button: Button, section: str, arrival: int) -> None:
        """Show a section, or the report itself, in the message with the button."""
        if query.message is None:
            await self._show(bot, query.from_user.id, None, button, section)
            return
        opened = self._opened(query.message)
        opened.last_tap = max(opened.last_tap, arrival)
        async with opened.lock:
            # Only the last of several quick taps counts.
            if arrival == opened.last_tap:
                await self._show(bot, query.from_user.id, query.message, button, section)

    async def _show(
        self,
        bot: Bot,
        user_id: int,
        message: MaybeInaccessibleMessageUnion | None,
        button: Button,
        section: str,
    ) -> MaybeInaccessibleMessageUnion | None:
        """Put a section of the stored report where `message` is, or send it. Return the message that shows it.

        Whoever calls this holds the lock of `message`. None: there is no report.
        """
        report = await load_latest(self.deps.pool, button.cui, button.lang)
        if report is None:
            await self._say_gone(bot, user_id, button)
            return None
        lines = views.view(report, section, button.lang)
        choices = self._opened(message).choices if message else None
        keyboard = await self._keyboard(user_id, report, button.lang, section, choices is not None)
        if message:
            shown = await _replace(bot, message, lines, keyboard)
        else:
            shown = await messages.send(bot, user_id, lines, keyboard)
        opened = self._opened(shown)
        opened.section, opened.choices = section, choices
        return shown

    async def _say_gone(self, bot: Bot, user_id: int, button: Button) -> None:
        text = TEXTS[button.lang]["button.check_again"]
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[messages.button(text, "check", button.cui, button.lang)]])
        await messages.send(bot, user_id, [messages.notice(TEXTS[button.lang]["bot.report_gone"], "ℹ️")], keyboard)

    async def _refresh(
        self, bot: Bot, user_id: int, message: MaybeInaccessibleMessageUnion | None, button: Button
    ) -> None:
        """Bring the watch button of a message, and what is shown with it, up to date. It is not worth failing over."""
        if message is None:
            return
        cui, lang = button.cui, button.lang
        opened = self._opened(message)
        try:
            async with opened.lock:
                if opened.section == _LIST:
                    return
                chosen = opened.choices is not None
                # The button may be from before the last tap on a section.
                section = opened.section or button.section
                report = await load_latest(self.deps.pool, cui, lang) if section else None
                if report:
                    text = messages.split(views.view(report, section, lang))[0]
                    await _edit(bot, message, text, await self._keyboard(user_id, report, lang, section, chosen))
                    return
                watched = await db.is_watched(self.deps.pool, user_id, cui)
                if section:
                    keyboard = messages.report_keyboard(cui, lang, watched, button.stamp, section, chosen=chosen)
                else:
                    keyboard = messages.alert_keyboard(cui, lang, watched, button.stamp)
                await self._set_keyboard(bot, message, keyboard)
        except TelegramAPIError as error:
            # The message may be too old to change, or already as wanted.
            logger.info("a message could not be brought up to date: %s", kind_of(error))
        except Exception as error:
            logger.error("a message could not be brought up to date: %s", kind_of(error))

    # --- Watching and the PDF ---

    async def _stop_watching(self, query: CallbackQuery, bot: Bot, button: Button) -> None:
        """Remove a watch of the user who tapped, and say so only once it is gone."""
        try:
            await db.delete_watch(self.deps.pool, query.from_user.id, button.cui)
        except Exception as error:
            logger.error("a watch of %d could not be removed: %s", button.cui, kind_of(error))
            with contextlib.suppress(TelegramAPIError):
                await query.answer(TEXTS[button.lang]["bot.action_failed"], show_alert=True)
            return
        with contextlib.suppress(TelegramAPIError):
            await query.answer(TEXTS[button.lang]["bot.stopped_watching"])
        if button.action == "remove":
            await self._remove_button(query, bot, button.lang)
        else:
            await self._refresh(bot, query.from_user.id, query.message, button)

    async def _with_report(self, query: CallbackQuery, bot: Bot, button: Button) -> None:
        """The buttons that use the stored report, but leave open what is."""
        user_id, cui, lang = query.from_user.id, button.cui, button.lang
        if button.action == "watch" and await db.set_watch_lang(self.deps.pool, user_id, cui, lang):
            await self._refresh(bot, user_id, query.message, button)
            await messages.send(bot, user_id, [TEXTS[lang]["bot.already_watching"].format(cui=f"<code>{cui}</code>")])
            return
        report = await load_latest(self.deps.pool, cui, lang)
        if report is None:
            await self._say_gone(bot, user_id, button)
        elif button.action == "report":
            await self._show(bot, user_id, None, button, "brief")
        elif button.action == "watch":
            await self._watch(query, bot, report, button)
        else:
            data = await asyncio.to_thread(render_pdf, report, lang)
            name = f"{cui}_{report.created_at.astimezone(BUCHAREST).date().isoformat()}.pdf"
            await messages.retrying(lambda: bot.send_document(user_id, BufferedInputFile(data, name)))

    async def _watch(self, query: CallbackQuery, bot: Bot, report: Report, button: Button) -> None:
        """Start watching from a report that the user has seen."""
        user_id, cui, lang = query.from_user.id, button.cui, button.lang
        shown = query.message
        if messages.stamp(report) != button.stamp:
            # The stored report is not the one the button was under, so the user sees it first.
            shown = await self._show_current(query, bot, button)
        await db.save_watch(self.deps.pool, user_id, cui, lang, first_baseline(report), self.deps.now())
        await self._refresh(bot, user_id, query.message, button)
        if shown is not query.message:
            await self._refresh(bot, user_id, shown, button)
        lines = [TEXTS[lang]["bot.watching"].format(cui=f"<code>{cui}</code>")]
        watched = [r for r in report.results if r.source in WATCHED_SOURCES]
        incomplete = [r.source for r in watched if r.partial or r.status == "failed"]
        if incomplete:
            sources = ", ".join(TEXTS[lang][f"source.{source}"] for source in incomplete)
            lines += ["", messages.notice(TEXTS[lang]["bot.watching_incomplete"].format(sources=sources))]
        await messages.send(bot, user_id, lines)

    async def _show_current(
        self, query: CallbackQuery, bot: Bot, button: Button
    ) -> MaybeInaccessibleMessageUnion | None:
        """Show the report that is stored now: in the message with the button, unless that is an alert.

        Return the message that shows it.
        """
        user_id = query.from_user.id
        if query.message:
            opened = self._opened(query.message)
            async with opened.lock:
                section = opened.section or button.section
                if section and section != _LIST:
                    return await self._show(bot, user_id, query.message, button, section)
        return await self._show(bot, user_id, None, button, "brief")

    async def _set_keyboard(
        self, bot: Bot, message: MaybeInaccessibleMessageUnion, keyboard: InlineKeyboardMarkup
    ) -> None:
        # The message may be too old to change, or already as wanted. The buttons are not worth failing over.
        with contextlib.suppress(TelegramAPIError):
            await bot.edit_message_reply_markup(
                chat_id=message.chat.id, message_id=message.message_id, reply_markup=keyboard
            )

    async def _remove_button(self, query: CallbackQuery, bot: Bot, lang: Lang) -> None:
        """Take the removed watch off the list it was tapped in."""
        markup = getattr(query.message, "reply_markup", None)
        if markup is None:
            return
        rows = [row for row in markup.inline_keyboard if row[0].callback_data != query.data]
        if rows:
            await self._set_keyboard(bot, query.message, InlineKeyboardMarkup(inline_keyboard=rows))
        else:
            with contextlib.suppress(TelegramAPIError):
                await _edit(bot, query.message, messages.notice(TEXTS[lang]["bot.no_watches"], "🔔"))


async def _log_error(event: ErrorEvent) -> bool:
    logger.error("an update could not be handled: %s", kind_of(event.exception))
    return True


def create_dispatcher(deps: Deps) -> Dispatcher:
    # No conversation state is kept, so that nothing is stored for someone who is refused.
    dispatcher = Dispatcher(disable_fsm=True)
    dispatcher.update.outer_middleware(_Access(deps))
    handlers = _Handlers(deps)
    dispatcher.message.register(handlers.start, Command("start"))
    dispatcher.message.register(handlers.check_command, Command("check"))
    dispatcher.message.register(handlers.compare_command, Command("compare"))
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
    """Answer updates, watch companies and keep the registry data new until SIGINT or SIGTERM.

    Updates that arrived while the bot was not running are handled too. A check still running at the end is
    cancelled, and its user is told to ask again.
    """
    dispatcher = create_dispatcher(deps)
    conflicts = _Conflicts(dispatcher.stop_polling)
    bot.session.middleware(conflicts)
    await register_commands(bot)
    if not deps.settings.allowed_user_ids:
        logger.warning("ALLOWED_USER_IDS is empty: nobody can use the bot")

    async def work_once_polling() -> None:
        # A second process with the same token gives up before this, and so checks nothing and sends no alerts.
        await conflicts.polled.wait()
        await asyncio.gather(watch_forever(bot, deps), update_forever(deps))

    scheduler = asyncio.create_task(work_once_polling())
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
