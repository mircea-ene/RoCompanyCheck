"""Telegram messages: a report as lines of HTML, the buttons under it, and sending them.

Text from a source is cleaned, made unable to link or mention anything, and escaped. Every line is complete HTML,
so a long message can be cut between any two lines.
"""

import asyncio
import html
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import date
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from company_check.cui import InvalidCui, parse_cui
from company_check.models import Report
from company_check.presentation import dates, day, pages, source_line, source_notes, status_of
from company_check.texts import TEXTS, Lang, format_date, printable

if TYPE_CHECKING:
    from company_check.watch import Change

# Telegram allows 4096, counted as the reader sees the text, in UTF-16 units. Some room is left.
_MESSAGE_LIMIT = 4000
# The most of one text from a source on a line, so that the line always fits in a message.
_TEXT_LIMIT = 1800
_WORD_JOINER = "\u2060"
# Seven or more digits, however grouped: what a phone or card number looks like.
_NUMBER = re.compile(r"\+?\d(?:[ ().\-]?\d){6,}")
# What a mention, hashtag, cashtag, command, link or address hangs on.
_TRIGGER = re.compile(r"([@#$/\\.:])(?=\S)")
_CALLBACK = re.compile(r"(check|pdf|src|watch|unwatch|remove|lang):([0-9]{1,10}):(ro|en)")
_SEVERITY_MARKS = {"serious": "🔴", "warning": "🟠", "info": "🔵"}
_ATTEMPTS = 3
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def inert(text: str) -> str:
    """The text with invisible word joiners, so that Telegram makes no link or mention out of any part of it.

    A word joiner ends what Telegram recognises as an address, and reads as nothing.
    """
    text = _NUMBER.sub(lambda match: _WORD_JOINER.join(match[0]), printable(text))
    return _TRIGGER.sub(rf"\1{_WORD_JOINER}", text)


def _clip(text: str) -> str:
    return text if len(text) <= _TEXT_LIMIT else f"{text[:_TEXT_LIMIT]}…"


def safe(text: object) -> str:
    """Text from a source, ready to be put into a message."""
    return html.escape(inert(_clip(str(text))), quote=False)


def code(text: object) -> str:
    """Text from a source that stands by itself. Telegram recognises nothing inside `code`, and a tap copies it."""
    return f"<code>{html.escape(printable(_clip(str(text))), quote=False)}</code>"


def _heading(text: str) -> str:
    return f"<b>{html.escape(text, quote=False)}</b>"


def _company_lines(report: Report) -> list[str]:
    company = report.company
    reg_no = f", {safe(company.reg_no)}" if company.reg_no else ""
    return [code(company.name), f"CUI {code(company.cui)}{reg_no}"]


def brief(report: Report, lang: Lang) -> list[str]:
    texts = TEXTS[lang]
    flags = [
        f"{_SEVERITY_MARKS[flag.severity]} {texts[f'flag.{flag.code}.title']} ({texts[f'severity.{flag.severity}']})"
        for flag in report.flags
    ]
    return [
        *_company_lines(report),
        "",
        _heading(texts["report.flags"]),
        *(flags or [texts["report.no_flags"]]),
        "",
        _heading(texts["report.summary"]),
        *(f"• {safe(sentence.text)}" for sentence in report.sentences),
        "",
        texts["report.checked_on"].format(date=day(report.created_at, lang)),
        texts["report.disclaimer"],
    ]


def sources_view(report: Report, lang: Lang) -> list[str]:
    lines = [*_company_lines(report), "", _heading(TEXTS[lang]["report.sources"])]
    for result in report.results:
        lines += ["", _heading(source_line(result.source, status_of(result), lang)), *source_notes(result.source, lang)]
        for page in pages(result):
            link = f'<a href="{html.escape(page.url)}">{html.escape(urlsplit(page.url).netloc)}</a>'
            lines.append(f"{link}: {dates(page.retrieved_at, page.as_of, lang)}")
    return [*lines, "", TEXTS[lang]["report.disclaimer"]]


def _change_line(change: "Change", lang: Lang) -> str:
    texts = TEXTS[lang]
    match change.kind:
        case "flag_raised" | "flag_cleared":
            return texts[f"change.{change.kind}"].format(title=texts[f"flag.{change.values[0]}.title"])
        case "status_added" | "status_removed":
            return texts[f"change.{change.kind}"].format(status=safe(change.values[0]))
        case "vat" | "inactive":
            return texts[f"change.{change.kind}.{'yes' if change.values[0] else 'no'}"]
        case "name":
            old, new = change.values
            return texts["change.name"].format(old=code(old), new=code(new))
        case "balance_year":
            return texts["change.balance_year"].format(year=change.values[0])
        case "new_case":
            number, court, category, filed = change.values
            details = [
                safe(number),
                safe(court),
                safe(category),
                format_date(date.fromisoformat(filed), lang) if filed else "",
            ]
            return texts["change.new_case"].format(details=" · ".join(filter(None, details)))
    raise ValueError(f"unknown change: {change.kind}")


def change_lines(report: Report, changes: Sequence["Change"], lang: Lang) -> list[str]:
    """What a watcher is told. `report` is the company's new report."""
    texts = TEXTS[lang]
    court_notes = source_notes("courts", lang) if any(change.kind == "new_case" for change in changes) else []
    return [
        _heading(texts["watch.changes"]),
        *_company_lines(report),
        "",
        *(f"• {_change_line(change, lang)}" for change in changes),
        *court_notes,
        "",
        texts["report.checked_on"].format(date=day(report.created_at, lang)),
        texts["report.disclaimer"],
    ]


def gone_lines(name: str, cui: int, lang: Lang) -> list[str]:
    return [code(name), f"CUI {code(cui)}", TEXTS[lang]["watch.gone"], "", TEXTS[lang]["report.disclaimer"]]


def _visible_length(line: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]*>", "", line)).encode("utf-16-le")) // 2


def split(lines: Sequence[str]) -> list[str]:
    """The lines as messages that Telegram accepts, cut only between lines."""
    parts: list[list[str]] = [[]]
    length = 0
    for line in lines:
        size = _visible_length(line) + 1
        if parts[-1] and length + size > _MESSAGE_LIMIT:
            parts.append([])
            length = 0
        parts[-1].append(line)
        length += size
    return ["\n".join(part) for part in parts]


# --- Buttons ---


def callback_data(action: str, cui: int, lang: Lang) -> str:
    return f"{action}:{cui}:{lang}"


def parse_callback(data: str | None) -> tuple[str, int, Lang] | None:
    """The action, CUI and language of a button, or None. A client can send any data, so it is checked like input."""
    match = _CALLBACK.fullmatch(data or "")
    if match is None:
        return None
    action, digits, lang = match.groups()
    if action == "lang":
        return (action, 0, lang) if digits == "0" else None
    try:
        cui = parse_cui(digits)
    except InvalidCui:
        return None
    return action, cui, lang


def button(text: str, action: str, cui: int, lang: Lang) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback_data(action, cui, lang))


def report_keyboard(cui: int, lang: Lang, watched: bool) -> InlineKeyboardMarkup:
    texts = TEXTS[lang]
    watch = "unwatch" if watched else "watch"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [button(texts["button.pdf"], "pdf", cui, lang), button(texts["button.sources"], "src", cui, lang)],
            [button(texts[f"button.{watch}"], watch, cui, lang)],
        ]
    )


# --- Sending ---


async def retrying[T](call: Callable[[], Awaitable[T]]) -> T:
    """Make a request, waiting as long as Telegram asks when there have been too many."""
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            return await call()
        except TelegramRetryAfter as error:
            if attempt == _ATTEMPTS:
                raise
            await asyncio.sleep(error.retry_after)
    raise AssertionError("unreachable")


async def send(bot: Bot, chat_id: int, lines: Sequence[str], keyboard: InlineKeyboardMarkup | None = None) -> None:
    """Send the lines, as more than one message if needed. The buttons go under the last one."""
    parts = split(lines)
    for number, part in enumerate(parts, 1):
        markup = keyboard if number == len(parts) else None
        await retrying(
            lambda text=part, markup=markup: bot.send_message(
                chat_id, text, parse_mode="HTML", link_preview_options=NO_PREVIEW, reply_markup=markup
            )
        )
