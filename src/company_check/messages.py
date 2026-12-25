"""Telegram messages: what they are made of, the alerts and lists, the buttons, and sending them. Reports: views.py.

Text from a source is cleaned, made unable to link or mention anything, and escaped. Every line is complete HTML,
so a long message can be cut between any two lines.
"""

import asyncio
import html
import re
from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputRichMessage, LinkPreviewOptions, Message

from company_check.compare import Column, Table
from company_check.court_names import court_name
from company_check.cui import InvalidCui, parse_cui
from company_check.find import Found
from company_check.models import Report
from company_check.presentation import day, number_of, old_registry, source_notes
from company_check.texts import TEXTS, Lang, format_date, printable

if TYPE_CHECKING:
    from company_check.watch import Change

# Telegram allows 4096, counted as the reader sees the text, in UTF-16 units. Some room is left.
MESSAGE_LIMIT = 4000
# The most of one text from a source on a line, so that the line always fits in a message.
_TEXT_LIMIT = 1800
# The most of a company's name above a message.
_NAME_LIMIT = 200
# The most of a name on a button.
NAME_ON_BUTTON = 40
# The most of a name at the head of a column, so that three columns fit on a phone.
_NAME_IN_TABLE = 12
# The parts of a report that a button opens, in the order of the buttons. "brief" is the report itself.
SECTIONS = ("risk", "finances", "tax", "courts", "suing", "contracts", "people", "sources")
_WORD_JOINER = "\u2060"
# Seven or more digits, however grouped: what a phone or card number looks like.
_NUMBER = re.compile(r"\+?\d(?:[ ().\-]?\d){6,}")
# What a mention, hashtag, cashtag, command, link or address hangs on.
_TRIGGER = re.compile(r"([@#$/\\.:])(?=\S)")
# The buttons that watch or stop watching also say which report they are under, and what it shows. Under an alert, and
# in messages from an earlier version of the code, they do not say what.
# Finances also has its older periods of three years: "finances2" is the one before the newest.
_SECTION = rf"(brief|finances[2-9]|{'|'.join(SECTIONS)})"
_CALLBACK = re.compile(
    r"(?:(check|pick|list|details|pdf|src|remove|lang|report|compare)|(watch|unwatch)|(open)):([0-9]{1,10}):(ro|en)"
    rf"(?(2):([0-9]{{1,17}})(?::{_SECTION})?)(?(3):{_SECTION})"
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ATTEMPTS = 3
# The longest flood wait sat out for someone who is waiting.
_MAX_WAIT_SECONDS = 60
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def base_section(section: str) -> str:
    """The section without the number of its period."""
    return "finances" if section.startswith("finances") else section


def inert(text: str) -> str:
    """The text with invisible word joiners, so that Telegram makes no link or mention out of any part of it.

    A word joiner ends what Telegram recognises as an address, and reads as nothing.
    """
    text = _NUMBER.sub(lambda match: _WORD_JOINER.join(match[0]), printable(text))
    return _TRIGGER.sub(rf"\1{_WORD_JOINER}", text)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}…"


def safe(text: object, limit: int = _TEXT_LIMIT) -> str:
    """Text from a source, ready to be put into a message."""
    return html.escape(inert(_clip(str(text), limit)), quote=False)


def code(text: object, limit: int = _TEXT_LIMIT) -> str:
    """Text from a source that stands by itself. Telegram recognises nothing inside `code`, and a tap copies it."""
    return f"<code>{html.escape(printable(_clip(str(text), limit)), quote=False)}</code>"


def heading(icon: str, text: str) -> str:
    return f"{icon} <b>{html.escape(text, quote=False)}</b>"


def notice(text: str, icon: str = "⚠️") -> str:
    """One of the bot's own texts as a message: what it is about in bold, and the rest below."""
    title, stop, rest = text.partition(". ")
    if not rest:
        return f"{icon} {html.escape(text, quote=False)}"
    return f"{heading(icon, title + stop.strip())}\n{html.escape(rest, quote=False)}"


def company_lines(name: str, cui: int, reg_no: str = "") -> list[str]:
    """What stands above everything about a company."""
    number = f" · {safe(reg_no)}" if reg_no else ""
    return [f"🏢 <b>{safe(name, _NAME_LIMIT)}</b>", f"CUI {code(cui)}{number}"]


def report_company_lines(report: Report) -> list[str]:
    return company_lines(report.company.name, report.company.cui, report.company.reg_no)


def closing_line(report: Report, lang: Lang) -> str:
    """What stands under everything taken from a report."""
    return _closing("report.checked_on", day(report.created_at, lang), lang)


def _closing(key: str, date_text: str, lang: Lang) -> str:
    return f"<i>{TEXTS[lang][key].format(date=date_text)} · {TEXTS[lang]['report.disclaimer']}</i>"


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
            words = f".{number_of(change.values[0])}" if change.kind in ("not_monitored", "partly_monitored") else ""
            return texts[f"change.{change.kind}{words}"].format(source=f"{source[0].upper()}{source[1:]}")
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
    court_notes = ["", " ".join(source_notes("courts", lang))] if about_courts else []
    return [
        heading("🔔", texts["watch.changes"]),
        "",
        *report_company_lines(report),
        "",
        *(f"• {_change_line(change, lang)}" for change in changes),
        *court_notes,
        "",
        closing_line(report, lang),
    ]


def notice_lines(name: str, cui: int, changes: Sequence["Change"], today: date, lang: Lang) -> list[str]:
    """What a watcher is told on a day without a report."""
    texts = TEXTS[lang]
    # Only an answer of ANAF makes it a check.
    checked = any(change.kind == "company_gone" for change in changes)
    return [
        heading("🔔", texts["watch.notice"]),
        "",
        *company_lines(name, cui),
        "",
        *(f"• {_change_line(change, lang)}" for change in changes),
        "",
        _closing("report.checked_on" if checked else "watch.as_of", format_date(today, lang), lang),
    ]


def found_lines(found: Found, lang: Lang, today: date) -> list[str]:
    """What a search by name found."""
    texts = TEXTS[lang]
    file_date = format_date(found.file_date, lang)
    old = [f"⚠️ {note}" for note in old_registry(found.file_date, today, lang)]
    if not found.matches:
        return [notice(texts["find.none"].format(date=file_date), "🔎"), *old]
    companies = []
    for number, match in enumerate(found.matches, 1):
        parts = [f"CUI {code(match.cui)}", safe(match.reg_no)]
        if match.county:
            parts.insert(0, f"<b>{safe(match.county)}</b>")
        if match.struck_off:
            parts.append(texts["find.struck_off"])
        companies.append(f"{number}. {code(match.name)}\n{' · '.join(parts)}")
    return [
        notice(texts["find.one" if len(companies) == 1 else "find.choose"], "🔎"),
        *([texts["find.more"]] if found.more else []),
        "",
        *companies,
        "",
        f"<i>{texts['find.source'].format(date=file_date)}</i>",
        *old,
    ]


def visible_length(line: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]*>", "", line)).encode("utf-16-le")) // 2


def _fitting(line: str) -> str:
    """The line, cut to fit a message if need be. A cut line loses its formatting, so that no tag is left open."""
    if visible_length(line) <= MESSAGE_LIMIT:
        return line
    # What stood in `code` until now needs the joiners, which count too.
    text = inert(html.unescape(re.sub(r"<[^>]*>", "", line)).replace(_WORD_JOINER, ""))
    cut = text.encode("utf-16-le")[: (MESSAGE_LIMIT - 1) * 2].decode("utf-16-le", errors="ignore")
    return f"{html.escape(cut, quote=False)}…"


class Rich(str):
    """A whole message in the HTML of Telegram's rich messages, which can have tables."""

    __slots__ = ()

    def content(self) -> InputRichMessage:
        return InputRichMessage(html=self, skip_entity_detection=True)


def _column_head(column: Column) -> str:
    name = "" if column.name is None else f"{html.escape(inert(_short(column.name)), quote=False)}<br>"
    return f'<th align="right">{name}{column.cui}</th>'


def _escaped(lines: Sequence[str], between: str = "<br>") -> str:
    return between.join(html.escape(line, quote=False) for line in lines)


def _table_message(table: Table, lang: Lang, name_limit: int, notes: Sequence[str]) -> Rich:
    texts = TEXTS[lang]
    names = []
    for column in table.columns:
        name = "" if column.name is None else f"<b>{safe(column.name, name_limit)}</b><br>"
        info = f"<br>{_escaped(column.info)}" if column.info else ""
        names.append(f"<p>{name}CUI {code(column.cui)}{info}</p>")
    head = "".join(map(_column_head, table.columns))
    rows = [f'<tr><th align="left">{texts["finances.unit"]}</th>{head}</tr>']
    for row in table.rows:
        cells = "".join(f'<td align="right">{_escaped(cell)}</td>' for cell in row.cells)
        rows.append(f"<tr><td>{html.escape(row.label, quote=False)}</td>{cells}</tr>")
    parts = [
        f"<p>{heading('⚖️', texts['compare.title'])}</p>",
        *names,
        f"<table bordered striped compact>\n{chr(10).join(rows)}\n</table>",
        *([f"<p>{_escaped(notes)}</p>"] if notes else []),
        f"<p><i>{texts['report.disclaimer']}</i></p>",
    ]
    return Rich("\n".join(parts))


def comparison(table: Table, lang: Lang) -> Rich:
    """The companies side by side, with their full names above the table. The cells are cleaned by who made them.

    If it is too long, the names above are cut first. Then notes go, from the last one, but never the first, which says
    how cases are matched.
    """
    attempts = [(limit, table.notes) for limit in (_NAME_LIMIT, 100, NAME_ON_BUTTON, _NAME_IN_TABLE)]
    attempts += [(_NAME_IN_TABLE, table.notes[:kept]) for kept in range(len(table.notes) - 1, 0, -1)]
    for name_limit, notes in attempts:
        message = _table_message(table, lang, name_limit, notes)
        # A break of a line or cell counts as a character.
        if visible_length(re.sub(r"<br>|</t[dh]>", " ", message)) <= MESSAGE_LIMIT:
            break
    return message


def comparison_lines(table: Table, lang: Lang) -> list[str]:
    """The comparison without a table, for when Telegram refuses the rich message."""
    texts = TEXTS[lang]
    lines = [heading("⚖️", texts["compare.title"])]
    for number, column in enumerate(table.columns):
        lines.append("")
        if column.name is not None:
            lines.append(f"<b>{safe(column.name, _NAME_LIMIT)}</b>")
        lines.append(f"CUI {code(column.cui)}")
        lines += [_escaped([line]) for line in column.info]
        lines += [_escaped([f"{row.label}: {'; '.join(row.cells[number])}"]) for row in table.rows]
    return [*lines, "", *(_escaped([note]) for note in table.notes), f"<i>{texts['report.disclaimer']}</i>"]


def split(lines: Sequence[str]) -> list[str]:
    """The lines as messages that Telegram accepts, cut only between lines. A rich message stays as it is."""
    if len(lines) == 1 and isinstance(lines[0], Rich):
        return [lines[0]]
    parts: list[list[str]] = [[]]
    length = 0
    for line in map(_fitting, lines):
        size = visible_length(line) + 1
        if parts[-1] and length + size > MESSAGE_LIMIT:
            parts.append([])
            length = 0
        parts[-1].append(line)
        length += size
    return ["\n".join(part) for part in parts]


# --- Buttons ---


def stamp(report: Report) -> int:
    """What tells one report of a company from another: when it was made."""
    return (report.created_at - _EPOCH) // timedelta(microseconds=1)


class Button(NamedTuple):
    """What a button does."""

    action: str
    cui: int
    lang: Lang
    # Which report it is under. 0: it does not say.
    stamp: int = 0
    # What it opens, or what the report it is under shows. "": it does not say.
    section: str = ""


def callback_data(action: str, cui: int, lang: Lang, report_stamp: int = 0, section: str = "") -> str:
    data = f"{action}:{cui}:{lang}"
    if action in ("watch", "unwatch"):
        data += f":{report_stamp}"
    return f"{data}:{section}" if section else data


def parse_callback(data: str | None) -> Button | None:
    """What a button does, or None. A client can send any data, so it is checked."""
    match = _CALLBACK.fullmatch(data or "")
    if match is None:
        return None
    plain, watching, opening, digits, lang, report_stamp, shown, opened = match.groups()
    action = plain or watching or opening
    if action == "lang":
        return Button(action, 0, lang) if digits == "0" else None
    try:
        cui = parse_cui(digits)
    except InvalidCui:
        return None
    return Button(action, cui, lang, int(report_stamp or 0), shown or opened or "")


def button(
    text: str, action: str, cui: int, lang: Lang, report_stamp: int = 0, section: str = ""
) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback_data(action, cui, lang, report_stamp, section))


def _watch_button(cui: int, lang: Lang, watched: bool, stamp: int, section: str = "") -> InlineKeyboardButton:
    action = "unwatch" if watched else "watch"
    return button(TEXTS[lang][f"button.{action}"], action, cui, lang, stamp, section)


def report_keyboard(
    cui: int,
    lang: Lang,
    watched: bool,
    stamp: int,
    opened: str = "brief",
    offered: Collection[str] = SECTIONS,
    chosen: bool = False,
    around: Sequence[tuple[str, str]] = (),
) -> InlineKeyboardMarkup:
    """The buttons under a report: for the sections `offered`, and for the open one in any case.

    `around`: the label and section of each button above them, for the periods next to the one shown.

    Each says what a tap is to show, so a second tap changes nothing. `chosen`: the company was picked from a list,
    which a button brings back.
    """
    texts = TEXTS[lang]
    sections = []
    for section in SECTIONS:
        if section not in offered and section != base_section(opened):
            continue
        text = texts[f"button.{section}"]
        if section == base_section(opened):
            sections.append(button(f"▾ {text}", "open", cui, lang, section="brief"))
        else:
            sections.append(button(text, "open", cui, lang, section=section))
    if opened != "brief":
        sections.append(button(texts["button.back"], "open", cui, lang, section="brief"))
    rows = [sections[start : start + 2] for start in range(0, len(sections), 2)]
    if around:
        rows.insert(0, [button(text, "open", cui, lang, section=section) for text, section in around])
    if chosen:
        rows.append([button(texts["button.list"], "list", cui, lang)])
    rows.append([button(texts["button.compare"], "compare", cui, lang)])
    pdf = button(texts["button.pdf"], "pdf", cui, lang)
    return InlineKeyboardMarkup(inline_keyboard=[*rows, [pdf, _watch_button(cui, lang, watched, stamp, opened)]])


def alert_keyboard(cui: int, lang: Lang, watched: bool, stamp: int) -> InlineKeyboardMarkup:
    """The buttons under an alert. The report opens in a message of its own, so that the alert stays."""
    texts = TEXTS[lang]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [button(texts["button.report"], "report", cui, lang)],
            [button(texts["button.pdf"], "pdf", cui, lang), _watch_button(cui, lang, watched, stamp)],
        ]
    )


def found_keyboard(found: Found, lang: Lang) -> InlineKeyboardMarkup | None:
    """A button for each company found, which puts its report in the place of the list."""
    rows = []
    for match in found.matches:
        parts = [printable(match.name)[:NAME_ON_BUTTON], str(match.cui), printable(match.reg_no)]
        # These first, because a phone cuts the end of a long button.
        if match.county:
            parts.insert(0, printable(match.county))
        if match.struck_off:
            parts.insert(0, TEXTS[lang]["find.struck_off"])
        rows.append([button(" · ".join(parts), "pick", match.cui, lang)])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def _short(name: str) -> str:
    name = printable(name)
    return name if len(name) <= _NAME_IN_TABLE else f"{name[: _NAME_IN_TABLE - 1].rstrip()}…"


def comparison_keyboard(table: Table, lang: Lang) -> InlineKeyboardMarkup | None:
    """A button for each report in the table, which opens the stored one and checks nothing."""
    rows = [
        [button(f"📋 {printable(column.name)[:NAME_ON_BUTTON]} · {column.cui}", "report", column.cui, lang)]
        for column in table.columns
        if column.name is not None
    ]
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
) -> Message:
    """Send the lines, as more than one message if needed. The buttons go under the last one, which is returned."""
    parts = split(lines)
    for number, part in enumerate(parts, 1):
        markup = keyboard if number == len(parts) else None
        sent = await retrying(
            lambda text=part, markup=markup: (
                bot.send_rich_message(chat_id, text.content(), reply_markup=markup)
                if isinstance(text, Rich)
                else bot.send_message(
                    chat_id, text, parse_mode="HTML", link_preview_options=NO_PREVIEW, reply_markup=markup
                )
            ),
            max_wait,
        )
    return sent
