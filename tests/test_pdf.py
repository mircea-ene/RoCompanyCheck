import io
from datetime import UTC, date, datetime

import pytest
from facts import (
    HEALTHY_YEAR,
    NOT_OLD,
    OLD,
    OLD_NOTE,
    TODAY,
    company,
    courts,
    financials,
    own_case,
    registry,
    registry_of,
    vies,
    with_older,
)
from pypdf import PdfReader

from company_check import pdf
from company_check.models import Company, Reason, Report, Risk, SourceResult
from company_check.pdf import render_pdf
from company_check.rules import evaluate
from company_check.summary import template_summary
from company_check.texts import TEXTS


def make_report(results=None, name="EXEMPLU Șantier și Țară SRL", lang="ro") -> Report:
    results = results or [
        company(name=name),
        financials({2024: HEALTHY_YEAR, 2025: HEALTHY_YEAR}),
        courts(own_case("2025-05-05")),
        registry((1048, "funcțiune")),
    ]
    flags = evaluate(results, TODAY)
    return Report(
        company=Company(cui=14399840, name=name, reg_no="J40/1/1997", is_legal_entity=True),
        results=results,
        flags=flags,
        sentences=template_summary(results, flags, lang),
        created_at=datetime(2026, 12, 23, 10, tzinfo=UTC),
    )


def pages(data: bytes) -> list[str]:
    return [page.extract_text() for page in PdfReader(io.BytesIO(data)).pages]


def squashed(text: str) -> str:
    """Without white space, which wrapping changes."""
    return "".join(text.split())


def links(data: bytes) -> set[str]:
    return {
        str(note.get_object()["/A"]["/URI"])
        for page in PdfReader(io.BytesIO(data)).pages
        for note in page.get("/Annots", [])
    }


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_pdf_has_the_brief_the_facts_and_the_cases(lang):
    report = make_report(lang=lang)

    text = squashed(" ".join(pages(render_pdf(report, lang))))

    expected = [report.company.name, "14399840", "J40/1/1997", "ș", "ț", "ă", "Ș", "Ț", "STR. SECRETA 9"]
    expected += [sentence.text for sentence in report.sentences]
    expected += [TEXTS[lang][f"flag.{flag.code}.title"] for flag in report.flags]
    expected += ["1234/3/2025", "Tribunalul București", "Faliment", "Debitor", "funcțiune"]
    expected += [TEXTS[lang]["report.matched_by_name"]]
    for value in expected:
        assert squashed(value) in text, value


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_pdf_says_that_a_source_without_flags_could_not_be_checked(lang):
    results = [company(), financials({2025: HEALTHY_YEAR}), courts()]
    results.append(SourceResult(source="registry", status="failed", facts=[]))

    text = squashed(" ".join(pages(render_pdf(make_report(results, lang=lang), lang))))

    for expected in ("report.no_flags.gaps", "summary.no_flags.gaps", "status.many.failed"):
        assert squashed(TEXTS[lang][expected]) in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_old_registry_data_is_said_with_its_date(lang):
    old, newer = (
        squashed(
            " ".join(pages(render_pdf(make_report([company(), financials({}), courts(), registry_of(day)]), lang)))
        )
        for day in (OLD, NOT_OLD)
    )

    assert squashed(OLD_NOTE[lang]) in old
    assert squashed(OLD_NOTE[lang])[:30] not in newer


def test_every_source_url_is_written_and_linked():
    results = [
        company(),
        SourceResult(source="anaf_financials", status="failed", facts=[]),
        courts(),
        SourceResult(
            source="registry",
            status="not_found",
            facts=[],
            url="https://registry.example/" + "long-path/" * 30,
            retrieved_at=datetime(2026, 12, 20, tzinfo=UTC),
            as_of=date(2026, 12, 3),
        ),
    ]
    data = render_pdf(make_report(results), "ro")
    urls = {fact.source_url for result in results for fact in result.facts} | {results[3].url}

    assert links(data) == urls | {"https://www.anaf.ro/restante/", "https://mj.rnpm.ro/"}
    text = squashed(" ".join(pages(data)))
    for url in urls:
        assert squashed(url) in text
    assert squashed("Bilanțurile de la ANAF: nu s-au putut verifica") in text
    assert "3.12.2026" in text  # the date of the registry data


IMPORTED_URL = "https://data.gov.ro/dataset/bilant_2022"


@pytest.mark.parametrize(("lang", "said"), [("en", "retrieved 5 November 2026"), ("ro", "preluat la 05.11.2026")])
@pytest.mark.parametrize("live", [(2024, 2025), ()])
def test_the_source_of_the_imported_years_is_named_once(lang, said, live):
    sheets = financials(dict.fromkeys(live, HEALTHY_YEAR))
    if not live:
        sheets = sheets.model_copy(update={"status": "failed"})
    data = render_pdf(make_report([company(), with_older(sheets, imported=(2012, 2022))], lang=lang), lang)

    assert {url for url in links(data) if "data.gov.ro" in url} == {IMPORTED_URL}
    text = squashed(" ".join(pages(data)))
    assert squashed(f"{IMPORTED_URL} {said}") in text and text.count("data.gov.ro") == 1


@pytest.mark.parametrize("older", [{}, {"asked": (2019,)}])
def test_the_pdf_without_imported_years_is_as_before(older):
    report = make_report()
    results = [with_older(r, **older) if r.source == "anaf_financials" else r for r in report.results]
    changed = report.model_copy(update={"results": results})

    assert pages(render_pdf(changed, "ro")) == pages(render_pdf(report, "ro"))


@pytest.mark.parametrize(
    ("lang", "said"),
    [
        ("en", "ANAF balance sheets: none found for 2023–2025, the newest one found is from 2019"),
        ("ro", "Bilanțurile de la ANAF: niciunul găsit pentru 2023–2025, cel mai nou găsit este din 2019"),
    ],
)
def test_the_pdf_does_not_call_older_balance_sheets_no_data(lang, said):
    sheets = with_older(financials({}), asked=(2019,))
    report = make_report([company(), sheets, courts(), registry((1048, "funcțiune"))], lang=lang)

    text = squashed(" ".join(pages(render_pdf(report, lang))))

    assert squashed(said) in text
    assert squashed(TEXTS[lang]["status.many.not_found"]) not in text


def test_the_pdf_names_the_older_years_that_could_not_be_checked():
    sheets = with_older(financials({2025: HEALTHY_YEAR}), asked=(2019,))
    sheets = sheets.model_copy(update={"older": sheets.older.model_copy(update={"missing": [2008, 2009, 2015]})})
    report = make_report([company(), sheets, courts(), registry((1048, "funcțiune"))], lang="en")

    text = squashed(" ".join(pages(render_pdf(report, "en"))))

    # In the summary with other words.
    assert squashed("The years 2008–2009 could not be checked.") in text
    assert squashed("The balance sheet for 2015 could not be checked.") in text


def test_the_disclaimer_is_on_every_page_and_long_texts_wrap():
    name = "A" * 400
    statuses = [(2000 + n, f"stare {n} " + "cuvânt " * 40) for n in range(40)]
    results = [company(address="X" * 3000), courts(), registry(*statuses)]

    data = render_pdf(make_report(results, name=name), "en")

    texts = pages(data)
    assert len(texts) > 2
    for text in texts:
        assert squashed(TEXTS["en"]["report.disclaimer"]) in squashed(text)
    joined = squashed(" ".join(texts))
    assert joined.count("X") >= 3000 and "stare39" in joined


def test_control_characters_from_a_source_do_not_reach_the_pdf():
    text = " ".join(pages(render_pdf(make_report(name="ABC‮DEF\x1b SRL"), "en")))

    assert "‮" not in text and "\x1b" not in text
    assert "ABC DEF" in text


def test_case_dates_are_written_like_every_other_date_and_a_cut_list_says_so():
    found = courts(own_case("2025-05-05"))
    facts = [f.model_copy(update={"value": 452}) if f.key == "case_count" else f for f in found.facts]
    report = make_report([company(), found.model_copy(update={"facts": facts})])

    text = squashed(" ".join(pages(render_pdf(report, "en"))))

    for expected in ("Tribunalul București", "5 May 2025", "Shown below: 1 of 452 cases", "Cases found: 452"):
        assert squashed(expected) in text, expected
    assert "2025-05-05" not in text and "TribunalulBUCURESTI" not in text


def test_the_table_of_cases_repeats_its_header_and_keeps_each_case_on_one_page():
    cases = [own_case("2025-05-05", f"{n}/3/2025") for n in range(1, 41)]

    texts = pages(render_pdf(make_report([company(), courts(*cases)]), "en"))

    with_cases = [text for text in texts if "/3/2025" in text]
    assert len(with_cases) > 1
    for text in with_cases:
        assert "Court" in text and "Stage" in text
        # The court and the last line of the longest cell of each case are on the same page.
        assert squashed(text).count("Tribunalul") == squashed(text).count(squashed(TEXTS["en"]["case.own"]))


def test_a_huge_value_in_a_case_does_not_break_the_table():
    case = own_case("2025-05-05") | {"category": "cuvânt " * 3000, "role": "R" * 3000}

    text = squashed(" ".join(pages(render_pdf(make_report([company(), courts(case)]), "en"))))

    assert "cuvânt" in text and "1234/3/2025" in text


def test_the_balance_sheets_are_one_table_with_a_column_for_each_year():
    years = {
        2023: HEALTHY_YEAR | {"net_revenue": 111_000},
        2024: HEALTHY_YEAR | {"net_revenue": 222_000},
        2025: HEALTHY_YEAR | {"net_revenue": 333_000},
    }

    data = render_pdf(make_report([company(), financials(years)]), "en")
    text = "\n".join(pages(data))

    table = text[text.index("ANAF balance sheets") :]
    assert table.count("Net revenue") == 1
    assert [table.index(year) for year in ("2023", "2024", "2025")] == sorted(
        table.index(year) for year in ("2023", "2024", "2025")
    )
    for value in ("111,000", "222,000", "333,000", "300,000", "12"):
        assert value in table
    # A loss that is zero in every year says nothing next to the profit.
    assert "Net profit" in table and "Net loss" not in table


@pytest.mark.parametrize(
    ("years", "shown", "left_out"),
    [
        ([HEALTHY_YEAR | {"net_profit": 0, "net_loss": 7_000}], ["Net loss"], ["Net profit"]),
        ([HEALTHY_YEAR, HEALTHY_YEAR | {"net_profit": 0, "net_loss": 7_000}], ["Net loss", "Net profit"], []),
        ([HEALTHY_YEAR | {"net_profit": 0, "net_loss": 0}], ["Net loss", "Net profit"], []),
    ],
)
def test_profit_and_loss_rows(years, shown, left_out):
    results = [company(), financials(dict(enumerate(years, 2024)))]

    text = " ".join(pages(render_pdf(make_report(results), "en")))
    table = text[text.index("ANAF balance sheets") :]

    assert all(row in table for row in shown) and not any(row in table for row in left_out)


def test_each_flag_has_its_severity_written_on_it():
    results = [company(inactive=True, vat_payer=False), financials({2025: HEALTHY_YEAR | {"total_equity": -1}})]

    text = " ".join(pages(render_pdf(make_report(results), "en")))

    for label in ("SERIOUS", "WARNING", "NOTE"):
        assert label in text


def test_a_severity_label_does_not_color_what_follows():
    document = pdf._Document("en")
    before = document.fill_color

    document.flag("warning", "Net loss", "The newest balance sheet shows a net loss.")

    assert document.fill_color == before


def test_a_source_heading_is_never_left_alone_at_the_foot_of_a_page():
    for length in range(0, 60):
        cases = [own_case("2025-05-05", f"{n}/3/2025") for n in range(1, 1 + length % 7)]
        statuses = [(1048, "funcțiune"), (9001, "stare"), (9002, "altă stare")]
        results = [company(address="strada " * (10 + length * 9)), courts(*cases), registry(*statuses)]

        for text in pages(render_pdf(make_report(results), "en")):
            for heading, content in (("Court cases:", "Cases found"), ("Trade registry statuses:", "Status:")):
                if heading in text:
                    assert content in text, (length, heading)


@pytest.mark.parametrize("field", ["number", "court", "category", "stage", "role"])
def test_line_breaks_from_a_source_cannot_make_a_row_taller_than_a_page(field):
    case = own_case("2025-05-05") | {"stage": "Fond", field: "a\n" * 3000}

    data = render_pdf(make_report([company(), courts(case)]), "en")

    assert len(pages(data)) <= 3


def test_a_case_without_a_date_is_still_in_the_table():
    results = [company(), courts(own_case("") | {"date": None}), registry((1048, "funcțiune"))]

    text = squashed("".join(pages(render_pdf(make_report(results), "ro"))))

    assert "1234/3/2025" in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_tax_status_and_vies(lang):
    texts = TEXTS[lang]
    tax = company(vat_since="1994-07-01", vat_cash=False, vat_split=True, e_invoice=True, reactivated_on="2021-05-06")

    def text_with(*vat) -> str:
        results = [tax, financials({2025: HEALTHY_YEAR}), courts(), registry((1048, "funcțiune")), *vat]
        return squashed(" ".join(pages(render_pdf(make_report(results, lang=lang), lang))))

    invalid = text_with(vies(False))
    since, again = ("01.07.1994", "06.05.2021") if lang == "ro" else ("1 July 1994", "6 May 2021")
    for key, value in (
        ("vat_since", since),
        ("vat_cash", texts["no"]),
        ("vat_split", texts["yes"]),
        ("e_invoice", texts["yes"]),
        ("reactivated_on", again),
        ("valid", texts["no"]),
    ):
        assert squashed(f"{texts[f'fact.{key}']}: {value}") in invalid, key
    assert squashed(texts["vies.invalid"]) in invalid

    busy, old = text_with(SourceResult(source="vies", status="failed", facts=[])), text_with()
    name = texts["source.vies"][1:]
    assert squashed(f"{name}: {texts['status.one.failed']}") in busy
    assert squashed(f"{name}: {texts['details.not_in_report.one']}") in old
    for text in (busy, old):
        assert squashed(texts["fact.valid"]) not in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_pdf_has_the_risk_level_and_its_section(lang):
    risk = Risk(level="high", points=5, reasons=[Reason(code="net_loss", year=2025, amounts=[370_000])])
    report = make_report(lang=lang).model_copy(update={"risk": risk})
    texts = TEXTS[lang]

    text = squashed(" ".join(pages(render_pdf(report, lang))))

    line = f"{texts['risk.line']}: {texts['risk.level.high']} · {texts['risk.signs.one']}"
    assert text.count(squashed(line)) == 2
    assert text.index(squashed(line)) < text.index(squashed(texts["report.flags"]))
    for key in ("risk.frequency.high", "risk.limits"):
        assert squashed(texts[key]) in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_pdf_of_a_report_from_before_the_risk_level(lang):
    text = squashed(" ".join(pages(render_pdf(make_report(lang=lang), lang))))

    assert squashed(TEXTS[lang]["risk.not_in_report"]) in text
    assert squashed(TEXTS[lang]["risk.line"]) not in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_pdf_explains_a_state_from_a_court_case(lang):
    risk = Risk(level="state", points=0, reasons=[Reason(code="insolvency_case")])
    report = make_report(lang=lang).model_copy(update={"risk": risk})
    texts = TEXTS[lang]
    explanation = squashed(texts["flag.insolvency_case.explanation"])

    text = squashed(" ".join(pages(render_pdf(report, lang))))

    section = text.index(squashed(texts["section.risk"] + texts["risk.state_line"]))
    assert explanation in text[section:]
    # Once with the flag and once in the section, with the summary between them.
    assert text.count(explanation) == 2
    assert text.index(explanation) < text.index(squashed(texts["report.summary"])) < section
