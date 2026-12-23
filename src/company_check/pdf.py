"""The report as a PDF: the brief, then every fact by source, with its link and dates."""

import logging
from datetime import date
from pathlib import Path

from fpdf import FPDF

from company_check.models import Fact, Report, SourceResult
from company_check.presentation import Page, dates, day, identifiers, pages, source_line, source_notes, status_of
from company_check.summary import shown_figure
from company_check.texts import TEXTS, Lang, format_date, printable

_FONTS = Path(__file__).parent / "fonts"
_FAMILY = "dejavu"
_SIZE = 10
_LINE = 5
# Room below the text for the disclaimer and the page number.
_FOOTER = 20
_DATE_KEYS = ("registration_date", "inactive_since", "deregistered_on", "searched_from", "case_date")
# A block of up to this many lines is kept on one page.
_BLOCK = 12
_CASE_FIELDS = ("category", "stage", "role")

# It reports every table of the font at INFO, each time a PDF is made.
logging.getLogger("fontTools").setLevel(logging.WARNING)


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

    def line_of_text(
        self, text: str, *, size: int = _SIZE, bold: bool = False, indent: int = 0, link: str = ""
    ) -> None:
        """Write one paragraph, wrapped. All text goes through here, so none of it keeps control characters."""
        self.set_font(_FAMILY, "B" if bold else "", size)
        self.set_x(self.l_margin + indent)
        height = _LINE * size / _SIZE
        self.multi_cell(0, height, printable(text), align="L", link=link, new_x="LMARGIN", new_y="NEXT")

    def keep_together(self, lines: int) -> None:
        """Start a new page if this one has no room for a block of so many lines."""
        if self.will_page_break(min(lines, _BLOCK) * _LINE):
            self.add_page()

    def heading(self, text: str, size: int = 12) -> None:
        self.ln(3)
        # Never alone at the foot of a page.
        self.keep_together(5)
        self.line_of_text(text, size=size, bold=True)
        self.ln(1)


def _value(fact: Fact, lang: Lang) -> str:
    if isinstance(fact.value, bool):
        return TEXTS[lang]["yes" if fact.value else "no"]
    if fact.source == "anaf_financials" and fact.as_of:
        return shown_figure(fact, lang)
    if fact.key in _DATE_KEYS:
        try:
            return format_date(date.fromisoformat(str(fact.value)), lang)
        except ValueError:
            pass
    return str(fact.value)


def _number(fact: Fact) -> str:
    """What numbers the facts of one court case or registry status."""
    return fact.id.rpartition(".")[2]


def _write_case(document: _Document, case: dict[str, Fact], lang: Lang) -> None:
    texts = TEXTS[lang]
    title = [texts["case.title"].format(number=case["case_number"].value) if "case_number" in case else ""]
    title += [str(case["case_court"].value) if "case_court" in case else ""]
    title += [_value(case["case_date"], lang) if "case_date" in case else ""]
    document.ln(1)
    # The title, then a line for each detail.
    document.keep_together(len(case) - 1)
    document.line_of_text(" · ".join(filter(None, title)), bold=True, indent=4)
    for field in _CASE_FIELDS:
        if fact := case.get(f"case_{field}"):
            document.line_of_text(f"{texts[f'case.{field}']}: {fact.value}", indent=8)
    if fact := case.get("case_insolvency"):
        document.line_of_text(texts[f"case.{fact.value}"], indent=8)


def _write_page(document: _Document, source: str, page: Page, lang: Lang) -> None:
    document.ln(1)
    # The link and the dates, then the facts. The court cases, which follow, keep themselves together.
    document.keep_together(2 + sum(not fact.id[-1].isdigit() or source != "courts" for fact in page.facts))
    document.set_text_color(20, 60, 160)
    document.line_of_text(page.url, size=9, link=page.url)
    document.set_text_color(90)
    document.line_of_text(dates(page.retrieved_at, page.as_of, lang), size=9)
    document.set_text_color(0)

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
            document.line_of_text(f"{TEXTS[lang][f'fact.{fact.key}']}: {_value(fact, lang)}", indent=4)
    for status in statuses.values():
        name = status["status"].value if "status" in status else ""
        code = f" ({TEXTS[lang]['fact.status_code']}: {status['status_code'].value})" if "status_code" in status else ""
        document.line_of_text(f"{TEXTS[lang]['fact.status']}: {name}{code}", indent=4)
    total = next((fact.value for fact in page.facts if fact.key == "case_count"), 0)
    if cases and total > len(cases):
        document.line_of_text(TEXTS[lang]["case.shown"].format(shown=len(cases), total=total), indent=4)
    for case in cases.values():
        _write_case(document, case, lang)


def _write_source(document: _Document, result: SourceResult, lang: Lang) -> None:
    document.heading(source_line(result.source, status_of(result), lang), size=11)
    for note in source_notes(result.source, lang):
        document.line_of_text(note)
    for page in pages(result):
        _write_page(document, result.source, page, lang)


def render_pdf(report: Report, lang: Lang) -> bytes:
    """The PDF of a report in the language it was built in. It takes a while, so run it in a thread."""
    texts = TEXTS[lang]
    document = _Document(lang)
    company = report.company
    document.line_of_text(company.name, size=16, bold=True)
    document.line_of_text(identifiers(company))
    document.line_of_text(texts["report.checked_on"].format(date=day(report.created_at, lang)))

    document.heading(texts["report.flags"])
    for flag in report.flags:
        document.line_of_text(f"{texts[f'flag.{flag.code}.title']} ({texts[f'severity.{flag.severity}']})", bold=True)
        document.line_of_text(texts[f"flag.{flag.code}.explanation"], indent=4)
    if not report.flags:
        document.line_of_text(texts["report.no_flags"])

    document.heading(texts["report.summary"])
    for sentence in report.sentences:
        document.line_of_text(f"• {sentence.text}")

    document.heading(texts["report.sources"])
    for result in report.results:
        _write_source(document, result, lang)
    return bytes(document.output())
