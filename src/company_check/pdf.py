"""The report as a PDF: the brief, then every fact by source, with its link and dates."""

import logging
from collections.abc import Sequence
from pathlib import Path

from fpdf import FPDF
from fpdf.fonts import FontFace

from company_check.court_names import court_name
from company_check.details import (
    FIGURES,
    RNPM_URL,
    TAX_DEBTS_URL,
    Section,
    awards_section,
    balance,
    creditors_section,
    industry_table,
    overview_section,
    people_section,
    projects_section,
    risk_line,
    risk_section,
    suing_section,
)
from company_check.models import CourtParty, Fact, Report, SourceResult
from company_check.presentation import (
    Page,
    dates,
    day,
    identifiers,
    imported_pages,
    missing_years,
    no_flags,
    not_in_report,
    pages,
    result_line,
    result_notes,
    summary_texts,
    value_text,
)
from company_check.texts import TEXTS, Lang, format_date, printable

_FONTS = Path(__file__).parent / "fonts"
_FAMILY = "dejavu"
_SIZE = 10
_LINE = 5
# Room below the text for the disclaimer and the page number.
_FOOTER = 20
# A block of up to this many lines is kept on one page.
_BLOCK = 20
# Dark enough for white text, also printed in black and white.
_SEVERITY_COLORS = {"serious": (155, 28, 28), "warning": (133, 77, 0), "info": (55, 75, 105)}
_HEADINGS = FontFace(emphasis="BOLD", fill_color=(232, 232, 232))
# The widths of the columns of the cases: number, court, category, stage, role, date.
_CASE_WIDTHS = (21, 23, 23, 11, 15, 18)
# The most of one value from a source, so that a table row always fits on a page.
_VALUE_LIMIT = 300
_CASE_FIELDS = ("category", "stage", "role")

# Stands for a character that the font does not have.
_MISSING = "\u25a1"

# It reports every table of the font at INFO, each time a PDF is made.
logging.getLogger("fontTools").setLevel(logging.WARNING)
# It would write the characters missing from the font, which can come from a name, to the log.
logging.getLogger("fpdf.output").setLevel(logging.ERROR)


class _Document(FPDF):
    def __init__(self, lang: Lang) -> None:
        super().__init__(format="A4")
        self.lang = lang
        self.add_font(_FAMILY, "", _FONTS / "DejaVuSans.ttf")
        self.add_font(_FAMILY, "B", _FONTS / "DejaVuSans-Bold.ttf")
        self.set_auto_page_break(True, margin=_FOOTER)
        self.add_page()

    def footer(self) -> None:
        self.set_y(-_FOOTER + 4)
        self.set_text_color(90)
        self.line_of_text(TEXTS[self.lang]["report.disclaimer"], size=8)
        self.line_of_text(TEXTS[self.lang]["report.page"].format(page=self.page_no()), size=8)
        self.set_text_color(0)

    def _drawable(self, text: str) -> str:
        """The text with a mark for every character that the fonts do not have, instead of nothing at all."""
        known = [self.fonts[f"{_FAMILY}{style}"].cmap for style in ("", "B")]
        return "".join(char if char == "\n" or all(ord(char) in font for font in known) else _MISSING for char in text)

    def line_of_text(
        self, text: str, *, size: int = _SIZE, bold: bool = False, indent: int = 0, link: str = ""
    ) -> None:
        """Write one paragraph, wrapped. All text goes through here, so none of it keeps control characters."""
        self.set_font(_FAMILY, "B" if bold else "", size)
        self.set_x(self.l_margin + indent)
        height = _LINE * size / _SIZE
        self.multi_cell(0, height, self._drawable(printable(text)), align="L", link=link, new_x="LMARGIN", new_y="NEXT")

    def keep_together(self, lines: int) -> None:
        """Start a new page if this one has no room for a block of so many lines."""
        if self.will_page_break(min(lines, _BLOCK) * _LINE):
            self.add_page()

    def flag(self, severity: str, title: str, explanation: str) -> None:
        """A colored label with the severity written on it, the flag and what it means."""
        label = TEXTS[self.lang][f"severity.{severity}"].upper()
        self.keep_together(3)
        self.set_font(_FAMILY, "B", 8)
        width = self.get_string_width(label) + 4
        self.set_fill_color(*_SEVERITY_COLORS[severity])
        self.set_text_color(255)
        self.cell(width, _LINE, label, fill=True, align="C")
        # Back to the default: a table fills its rows with any other color left set.
        self.set_fill_color(0)
        self.set_text_color(0)
        self.line_of_text(title, bold=True, indent=width + 2)
        self.line_of_text(explanation, indent=width + 2)
        self.ln(1)

    def grid(self, rows: list[list[str]], widths: tuple[int, ...], align: tuple[str, ...], size: int) -> None:
        """A table whose first row is its header, repeated on each page. A row is never split between pages.

        A line break in a cell starts a new line, so values from a source must come through `_cell`.
        """
        self.set_font(_FAMILY, "", size)
        self.set_draw_color(190)
        with self.table(
            col_widths=widths,
            text_align=align,
            headings_style=_HEADINGS,
            line_height=_LINE * size / _SIZE,
            borders_layout="HORIZONTAL_LINES",
            v_align="TOP",
            padding=(0.8, 1),
        ) as table:
            for row in rows:
                table.row([self._drawable(cell) for cell in row])
        self.set_draw_color(0)

    def heading(self, text: str, size: int = 12, follows: int = 3) -> None:
        """A heading, on one page with at least the first `follows` lines under it."""
        self.ln(3)
        self.keep_together(follows + 2)
        self.line_of_text(text, size=size, bold=True)
        self.ln(1)


def _cell(text: str) -> str:
    """A value from a source as one line of limited length, ready for a table."""
    line = printable(text)
    return line if len(line) <= _VALUE_LIMIT else f"{line[:_VALUE_LIMIT]}…"


def _number(fact: Fact) -> str:
    """What numbers the facts of one court case or registry status."""
    return fact.id.rpartition(".")[2]


def _case_row(case: dict[str, Fact], lang: Lang) -> list[str]:
    texts = TEXTS[lang]

    def value(key: str) -> str:
        return _cell(value_text(case[key], lang)) if key in case else ""

    category = value("case_category")
    if insolvency := case.get("case_insolvency"):
        category = "\n".join(filter(None, [category, texts[f"case.{insolvency.value}"]]))
    court = court_name(value("case_court"))
    return [value("case_number"), court, category, value("case_stage"), value("case_role"), value("case_date")]


def _write_cases(document: _Document, cases: list[dict[str, Fact]], lang: Lang) -> None:
    texts = TEXTS[lang]
    header = [texts[f"case.{name}"] for name in ("number", "court", "category", "stage", "role", "date")]
    document.ln(1)
    document.keep_together(6)
    rows = [header, *(_case_row(case, lang) for case in cases)]
    document.grid(rows, _CASE_WIDTHS, ("LEFT",) * len(header), size=8)


def _write_balance(document: _Document, result: SourceResult, lang: Lang) -> None:
    """The balance sheets and the ratios as tables with a column for each year, after the links to each year's page.

    Then the link to the imported years, which the summary describes and the tables do not show.
    """
    for page in [*pages(result), *imported_pages(result)]:
        _write_link(document, page, lang)
    sheets = balance(result, lang)
    if not sheets.figures:
        return
    texts = TEXTS[lang]
    widths, align = (2, *(1 for _ in sheets.years)), ("LEFT", *("RIGHT" for _ in sheets.years))

    def write(header: str, rows: list[tuple[str, list[str | None]]]) -> None:
        shown = [[label, *(text or "—" for text in row)] for label, row in rows]
        document.grid([[header, *map(str, sheets.years)], *shown], widths, align, size=9)

    document.ln(1)
    write(texts["figures.header"], sheets.figures)
    if sheets.ratios:
        document.heading(texts["details.ratios"], size=10, follows=6)
        write(texts["ratio.header"], sheets.ratios)


def _write_industry(document: _Document, report: Report, lang: Lang) -> None:
    """The comparison with the industry, under the balance sheets."""
    if (found := industry_table(report, lang)) is None:
        return
    document.heading(TEXTS[lang]["industry.title"], size=10, follows=8 if found.rows else 2)
    if found.rows:
        document.line_of_text(found.intro)
        rows = [found.header, *([_cell(text) for text in row] for row in found.rows)]
        document.grid(rows, (3, 2, 2, 3), ("LEFT", "RIGHT", "RIGHT", "LEFT"), size=9)
        document.ln(1)
    for note in found.notes:
        document.line_of_text(note, size=9)


def _write_section(document: _Document, section: Section, table: Sequence[CourtParty] = ()) -> None:
    """A part of the details, under its source. The parties in `table` are its first lines, written as a table."""
    lines = section.lines[len(table) :]
    document.heading(section.title, size=10, follows=6 if table else len(lines) + len(section.notes))
    if table:
        texts = TEXTS[document.lang]
        header = [texts[f"parties.{name}"] for name in ("name", "count", "date")]
        rows = [
            [_cell(party.name), str(party.cases), format_date(party.latest, document.lang) if party.latest else ""]
            for party in table
        ]
        document.grid([header, *rows], (6, 1, 2), ("LEFT", "RIGHT", "LEFT"), size=8)
        document.ln(1)
    for line in lines:
        if line.url:
            document.set_text_color(20, 60, 160)
        document.line_of_text(f"{line.name}: {line.text}" if line.name else line.text, indent=4, link=line.url)
        document.set_text_color(0)
    for note in section.notes:
        document.line_of_text(note, size=9)


def _write_link(document: _Document, page: Page, lang: Lang) -> None:
    document.ln(1)
    document.set_text_color(20, 60, 160)
    document.line_of_text(page.url, size=9, link=page.url)
    document.set_text_color(90)
    document.line_of_text(dates(page.retrieved_at, page.as_of, lang), size=9)
    document.set_text_color(0)


def _write_page(document: _Document, source: str, page: Page, lang: Lang) -> None:
    # The link and the dates, then the facts. The table of cases, which follows, sees to its own pages.
    document.keep_together(2 + sum(not (source == "courts" and fact.id[-1].isdigit()) for fact in page.facts))
    _write_link(document, page, lang)

    cases: dict[str, dict[str, Fact]] = {}
    statuses: dict[str, dict[str, Fact]] = {}
    for fact in page.facts:
        if fact.value is None:
            continue
        if source == "courts" and fact.key.startswith("case_") and fact.key != "case_count":
            cases.setdefault(_number(fact), {})[fact.key] = fact
        elif source == "registry":
            statuses.setdefault(_number(fact), {})[fact.key] = fact
        else:
            document.line_of_text(f"{TEXTS[lang][f'fact.{fact.key}']}: {value_text(fact, lang)}", indent=4)
    for status in statuses.values():
        name = status["status"].value if "status" in status else ""
        code = f" ({TEXTS[lang]['fact.status_code']}: {status['status_code'].value})" if "status_code" in status else ""
        document.line_of_text(f"{TEXTS[lang]['fact.status']}: {name}{code}", indent=4)
    total = next((fact.value for fact in page.facts if fact.key == "case_count"), 0)
    if cases and total > len(cases):
        document.line_of_text(TEXTS[lang]["case.shown"].format(shown=len(cases), total=total), indent=4)
    if cases:
        _write_cases(document, list(cases.values()), lang)


def _first_block(result: SourceResult, notes: int) -> int:
    """How many lines of a source belong together with its heading."""
    listed = pages(result)
    lines = notes
    if result.source == "anaf_financials":
        # Every link, then the table: a header and a row for each figure.
        return lines + 2 * len([*listed, *imported_pages(result)]) + len(FIGURES) + 1
    if listed:
        lines += 2 + sum(not (result.source == "courts" and fact.id[-1].isdigit()) for fact in listed[0].facts)
    return lines


def _write_source(document: _Document, report: Report, result: SourceResult, lang: Lang) -> None:
    notes = result_notes(report, result, lang)
    title = result_line(report, result, lang)
    document.heading(title, size=11, follows=_first_block(result, len(notes)))
    for note in notes:
        document.line_of_text(note)
    if result.source == "anaf_financials":
        _write_balance(document, result, lang)
        for text in missing_years(result, lang):
            document.line_of_text(text)
        _write_industry(document, report, lang)
        return
    for page in pages(result):
        _write_page(document, result.source, page, lang)
    if result.overview:
        _write_section(document, overview_section(result, lang))
        _write_section(document, suing_section(result, lang), result.overview.suing)
        if creditors := creditors_section(result, lang):
            _write_section(document, creditors, result.overview.creditors or ())
    if result.awards:
        _write_section(document, awards_section(report, result.source, lang))
    if result.projects:
        _write_section(document, projects_section(report, lang))
    if result.source == "registry":
        _write_section(document, people_section(result, lang))


def render_pdf(report: Report, lang: Lang) -> bytes:
    """The PDF of a report in the language it was built in. It takes a while, so run it in a thread."""
    texts = TEXTS[lang]
    document = _Document(lang)
    company = report.company
    document.line_of_text(company.name, size=16, bold=True)
    document.line_of_text(identifiers(company))
    document.line_of_text(texts["report.checked_on"].format(date=day(report.created_at, lang)))
    if level := risk_line(report, lang, marked=False):
        document.line_of_text(level, bold=True)

    document.heading(texts["report.flags"])
    for flag in report.flags:
        explanation = texts[f"flag.{flag.code}.explanation"]
        document.flag(flag.severity, texts[f"flag.{flag.code}.title"], explanation)
    if not report.flags:
        document.line_of_text(no_flags(report, lang))

    document.heading(texts["report.summary"])
    for sentence in summary_texts(report):
        document.line_of_text(f"• {sentence}")

    _write_section(document, risk_section(report, lang))

    document.heading(texts["report.sources"])
    for result in report.results:
        _write_source(document, report, result, lang)
    for name, text in not_in_report(report, lang):
        document.heading(f"{name}: {text}", size=11, follows=1)

    for key, url in (("details.taxes", TAX_DEBTS_URL), ("details.pledges", RNPM_URL)):
        document.heading(texts[key], size=11)
        document.line_of_text(texts[f"{key}_note"])
        document.set_text_color(20, 60, 160)
        document.line_of_text(url, size=9, link=url)
        document.set_text_color(0)
    return bytes(document.output())
