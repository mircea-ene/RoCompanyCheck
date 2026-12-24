"""Telegram messages: a report as lines of HTML, the buttons under it, and sending them.

Text from a source is cleaned, made unable to link or mention anything, and escaped. Every line is complete HTML,
so a long message can be cut between any two lines.
"""

import asyncio
import html
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from company_check.court_names import court_name
from company_check.cui import InvalidCui, parse_cui
from company_check.details import TAX_DEBTS_URL, sections
from company_check.find import Found
from company_check.models import Report
from company_check.presentation import Page, dates, day, no_flags, pages, source_line, source_notes, status_of
from company_check.texts import TEXTS, Lang, format_date, printable

if TYPE_CHECKING:
    from company_check.watch import Change

# Telegram allows 4096, counted as the reader sees the text, in UTF-16 units. Some room is left.
_MESSAGE_LIMIT = 4000
# The most of one text from a source on a line, so that the line always fits in a message.
_TEXT_LIMIT = 1800
# The most of a name on a button.
NAME_ON_BUTTON = 40
_WORD_JOINER = "\u2060"
# Seven or more digits, however grouped: what a phone or card number looks like.
_NUMBER = re.compile(r"\+?\d(?:[ ().\-]?\d){6,}")
# What a mention, hashtag, cashtag, command, link or address hangs on.
_TRIGGER = re.compile(r"([@#$/\\.:])(?=\S)")
# The buttons that watch or stop watching also say which report they are under.
_CALLBACK = re.compile(
    r"(?:(check|details|pdf|src|remove|lang)|(watch|unwatch)):([0-9]{1,10}):(ro|en)(?(2):([0-9]{1,17}))"
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SEVERITY_MARKS = {"serious": "🔴", "warning": "🟠", "info": "🔵"}
_ATTEMPTS = 3
# The longest flood wait sat out for someone who is waiting.
_MAX_WAIT_SECONDS = 60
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
        *(flags or [no_flags(report, lang)]),
        "",
        _heading(texts["report.summary"]),
        *(f"• {safe(sentence.text)}" for sentence in report.sentences),
        "",
        texts["report.checked_on"].format(date=day(report.created_at, lang)),
        texts["report.disclaimer"],
    ]


def _link(url: str) -> str:
    return f'<a href="{html.escape(url)}">{html.escape(urlsplit(url).netloc)}</a>'


def _page_lines(found: Sequence[Page], lang: Lang) -> list[str]:
    return [f"{_link(page.url)}: {dates(page.retrieved_at, page.as_of, lang)}" for page in found]


def sources_view(report: Report, lang: Lang) -> list[str]:
    lines = [*_company_lines(report), "", _heading(TEXTS[lang]["report.sources"])]
    for result in report.results:
        lines += ["", _heading(source_line(result.source, status_of(result), lang)), *source_notes(result.source, lang)]
        lines += _page_lines(pages(result), lang)
    return [*lines, "", TEXTS[lang]["report.disclaimer"]]


def details(report: Report, lang: Lang) -> list[str]:
    """The figures, ratios, court overview and people that the brief leaves out."""
    texts = TEXTS[lang]
    lines = _company_lines(report)
    for section in sections(report, lang):
        lines += ["", _heading(section.title)]
        lines += [f"• {f'{code(line.name)}: ' if line.name else ''}{safe(line.text)}" for line in section.lines]
        lines += [html.escape(note, quote=False) for note in section.notes]
        lines += _page_lines(section.pages, lang)
    return [
        *lines,
        "",
        _heading(texts["details.taxes"]),
        texts["details.taxes_note"],
        _link(TAX_DEBTS_URL),
        "",
        texts["report.checked_on"].format(date=day(report.created_at, lang)),
        texts["report.disclaimer"],
    ]


def _change_line(change: "Change", lang: Lang) -> str:
    texts = TEXTS[lang]
    match change.kind:
        case "flag_raised" | "flag_cleared" | "flag_present":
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
        case "first_check" | "not_monitored" | "partly_monitored" | "fully_monitored":
            source = texts[f"source.{change.values[0]}"]
            return texts[f"change.{change.kind}"].format(source=f"{source[0].upper()}{source[1:]}")
        case "unchecked":
            return texts["change.unchecked"].format(date=format_date(date.fromisoformat(change.values[0]), lang))
        case "more_cases" | "older_cases":
            return texts[f"change.{change.kind}"].format(count=change.values[0])
        case "courts_renamed" | "found_again" | "company_gone" | "checked_again":
            return texts[f"change.{change.kind}"]
        case "new_case" | "found_case" | "misdated_case" | "own_case":
            number, court, category, filed = change.values
            day_filed = format_date(date.fromisoformat(filed), lang) if filed else None
            details = [safe(value) for value in (number, court_name(court), category, day_filed) if value]
            kind = "undated_case" if change.kind == "found_case" and not filed else change.kind
            return texts[f"change.{kind}"].format(details=" · ".join(details))
    raise ValueError(f"unknown change: {change.kind}")


def change_lines(report: Report, changes: Sequence["Change"], lang: Lang) -> list[str]:
    """What a watcher is told. `report` is the company's new report."""
    texts = TEXTS[lang]
    kinds = {"new_case", "found_case", "misdated_case", "own_case", "older_cases", "courts_renamed"}
    about_courts = any(change.kind in kinds or "insolvency_case" in change.values for change in changes)
    court_notes = source_notes("courts", lang) if about_courts else []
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


def notice_lines(name: str, cui: int, changes: Sequence["Change"], lang: Lang) -> list[str]:
    """What a watcher is told after a check that gave no report."""
    lines = [_change_line(change, lang) for change in changes]
    return [code(name), f"CUI {code(cui)}", *lines, "", TEXTS[lang]["report.disclaimer"]]


def found_lines(found: Found, lang: Lang) -> list[str]:
    """What a search by name found."""
    texts = TEXTS[lang]
    file_date = format_date(found.file_date, lang)
    if not found.matches:
        return [texts["find.none"].format(date=file_date)]
    companies = []
    for number, match in enumerate(found.matches, 1):
        parts = [code(match.name), f"CUI {code(match.cui)}", safe(match.reg_no)]
        if match.struck_off:
            parts.append(texts["find.struck_off"])
        companies.append(f"{number}. {' · '.join(parts)}")
    return [
        texts["find.one" if len(companies) == 1 else "find.choose"],
        *([texts["find.more"]] if found.more else []),
        "",
        *companies,
        "",
        texts["find.source"].format(date=file_date),
    ]


def _visible_length(line: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]*>", "", line)).encode("utf-16-le")) // 2


def _fitting(line: str) -> str:
    """The line, cut to fit a message if need be. A cut line loses its formatting, so that no tag is left open."""
    if _visible_length(line) <= _MESSAGE_LIMIT:
        return line
    # What stood in `code` until now needs the joiners, which count too.
    text = inert(html.unescape(re.sub(r"<[^>]*>", "", line)).replace(_WORD_JOINER, ""))
    cut = text.encode("utf-16-le")[: (_MESSAGE_LIMIT - 1) * 2].decode("utf-16-le", errors="ignore")
    return f"{html.escape(cut, quote=False)}…"


def split(lines: Sequence[str]) -> list[str]:
    """The lines as messages that Telegram accepts, cut only between lines."""
    parts: list[list[str]] = [[]]
    length = 0
    for line in map(_fitting, lines):
        size = _visible_length(line) + 1
        if parts[-1] and length + size > _MESSAGE_LIMIT:
            parts.append([])
            length = 0
        parts[-1].append(line)
        length += size
    return ["\n".join(part) for part in parts]


# --- Buttons ---


def stamp(report: Report) -> int:
    """What tells one report of a company from another: when it was made."""
    return (report.created_at - _EPOCH) // timedelta(microseconds=1)


def callback_data(action: str, cui: int, lang: Lang, report_stamp: int = 0) -> str:
    data = f"{action}:{cui}:{lang}"
    return f"{data}:{report_stamp}" if action in ("watch", "unwatch") else data


def parse_callback(data: str | None) -> tuple[str, int, Lang, int] | None:
    """The action, CUI, language and report of a button, or None. A client can send any data, so it is checked."""
    match = _CALLBACK.fullmatch(data or "")
    if match is None:
        return None
    other, watching, digits, lang, report_stamp = match.groups()
    action, report_stamp = other or watching, int(report_stamp or 0)
    if action == "lang":
        return (action, 0, lang, 0) if digits == "0" else None
    try:
        cui = parse_cui(digits)
    except InvalidCui:
        return None
    return action, cui, lang, report_stamp


def button(text: str, action: str, cui: int, lang: Lang, report_stamp: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback_data(action, cui, lang, report_stamp))


def report_keyboard(cui: int, lang: Lang, watched: bool, stamp: int) -> InlineKeyboardMarkup:
    texts = TEXTS[lang]
    watch = "unwatch" if watched else "watch"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                button(texts["button.details"], "details", cui, lang),
                button(texts["button.pdf"], "pdf", cui, lang),
                button(texts["button.sources"], "src", cui, lang),
            ],
            [button(texts[f"button.{watch}"], watch, cui, lang, stamp)],
        ]
    )


def found_keyboard(found: Found, lang: Lang) -> InlineKeyboardMarkup | None:
    """A button for each company found, which starts its check."""
    rows = []
    for match in found.matches:
        parts = [printable(match.name)[:NAME_ON_BUTTON], str(match.cui), printable(match.reg_no)]
        # First, because a phone cuts the end of a long button.
        if match.struck_off:
            parts.insert(0, TEXTS[lang]["find.struck_off"])
        rows.append([button(" · ".join(parts), "check", match.cui, lang)])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


# --- Sending ---


async def retrying[T](call: Callable[[], Awaitable[T]], max_wait: int = _MAX_WAIT_SECONDS) -> T:
    """Make a request, waiting as Telegram asks when there have been too many, but never longer than `max_wait`."""
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            return await call()
        except TelegramRetryAfter as error:
            if attempt == _ATTEMPTS or error.retry_after > max_wait:
                raise
            await asyncio.sleep(error.retry_after)
    raise AssertionError("unreachable")


async def send(
    bot: Bot,
    chat_id: int,
    lines: Sequence[str],
    keyboard: InlineKeyboardMarkup | None = None,
    max_wait: int = _MAX_WAIT_SECONDS,
) -> None:
    """Send the lines, as more than one message if needed. The buttons go under the last one."""
    parts = split(lines)
    for number, part in enumerate(parts, 1):
        markup = keyboard if number == len(parts) else None
        await retrying(
            lambda text=part, markup=markup: bot.send_message(
                chat_id, text, parse_mode="HTML", link_preview_options=NO_PREVIEW, reply_markup=markup
            ),
            max_wait,
        )
