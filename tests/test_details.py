import io
import logging
from datetime import UTC, date, datetime

import pytest
from facts import (
    CREDITOR,
    HEALTHY_YEAR,
    MORE_FIGURES,
    PERSON,
    SUING,
    SUING_PERSON,
    TODAY,
    award,
    company,
    contracts,
    courts,
    detailed_courts,
    eu_award,
    eu_funds,
    financials,
    healthy,
    project,
    registry,
    represented,
    sanctions,
    tenders,
    vies,
    won,
)
from pypdf import PdfReader

from company_check import cli
from company_check.details import periods, sections
from company_check.models import Company, CourtParty, Older, Report, Representative, Sentence, SourceResult
from company_check.pdf import render_pdf
from company_check.presentation import summary_texts
from company_check.rules import evaluate
from company_check.texts import TEXTS

YEAR = HEALTHY_YEAR | MORE_FIGURES
TITLES = [
    "details.balance",
    "details.ratios",
    "details.overview",
    "details.suing",
    "details.creditors",
    "details.people",
    "details.taxes",
]


def failed(source) -> SourceResult:
    return SourceResult(source=source, status="failed", facts=[])


def make(balance=None, cases=None, people=None, registered=None) -> Report:
    registered = registered or registry((1048, "funcțiune"))
    results = [
        company(),
        balance or financials({2024: YEAR, 2025: YEAR}),
        cases or detailed_courts(),
        registered.model_copy(update={"representatives": people or represented()}),
    ]
    return Report(
        company=Company(cui=14399840, name="EXEMPLU SRL", reg_no="J40/1/1997", is_legal_entity=True),
        results=results,
        flags=evaluate(results, TODAY),
        sentences=[],
        created_at=datetime(2026, 12, 23, 10, tzinfo=UTC),
    )


def section(report: Report, title: str, lang="en") -> list[str]:
    (found,) = [part for part in sections(report, lang) if part.title == TEXTS[lang][title]]
    return [*(f"{line.name}: {line.text}" if line.name else line.text for line in found.lines), *found.notes]


def pdf_text(report: Report, lang="en") -> str:
    pages = PdfReader(io.BytesIO(render_pdf(report, lang))).pages
    return "".join("".join(page.extract_text() for page in pages).split())


def squashed(text: str) -> str:
    return "".join(text.split())


# --- Figures and ratios ---


@pytest.mark.parametrize(
    ("lang", "figure", "ratio"),
    [
        ("en", "Cash: 101,500 (2024), 101,500 (2025)", "0.30x (2024), 0.30x (2025)"),
        ("ro", "Casa și conturi la bănci: 101.500 (2024), 101.500 (2025)", "0,30x (2024), 0,30x (2025)"),
    ],
)
def test_figures_and_ratios(lang, figure, ratio):
    report = make()
    assert figure in section(report, "details.balance", lang)
    ratios = section(report, "details.ratios", lang)
    assert ratios[0] == f"{TEXTS[lang]['ratio.debt_to_equity']}: {ratio}"
    assert ("2,67x" if lang == "ro" else "2.67x") in ratios[1]


@pytest.mark.parametrize(
    ("values", "debt_to_equity", "assets_to_debt"),
    [
        ({"total_equity": -5}, "no ratio, because equity is negative", "2.67x"),
        ({"total_equity": 0}, "no ratio, because equity is zero", "2.67x"),
        ({"total_debt": 0}, "0.00x", "no ratio, because no debt is reported"),
        ({"total_debt": 1}, "<0.01x", "240,000.00x"),
        ({"total_debt": 1_500, "current_assets": 0}, "0.01x", "0.00x"),
    ],
)
def test_there_is_a_ratio_only_with_a_positive_divisor(values, debt_to_equity, assets_to_debt):
    first, second, *_ = section(make(financials({2025: YEAR | values})), "details.ratios")
    assert first.endswith(f": {debt_to_equity} (2025)")
    assert second.endswith(f": {assets_to_debt} (2025)")


def test_a_ratio_needs_both_figures_of_the_same_year():
    lacking = {key: value for key, value in YEAR.items() if key != "total_equity"}
    first, *_ = section(make(financials({2024: YEAR, 2025: lacking})), "details.ratios")
    assert first.endswith("0.30x (2024)")


def test_the_unit_of_the_figures_is_said():
    assert section(make(), "details.balance")[-1] == "Amounts in lei; employees: average number."


def test_the_second_ratio_is_not_called_liquidity_of_short_term_debt():
    for lang in ("ro", "en"):
        assert "lichidit" not in TEXTS[lang]["ratio.assets_to_debt"].lower()
        assert "liquidity" not in TEXTS[lang]["ratio.assets_to_debt"].lower()


# --- Courts ---


def test_the_court_overview_adds_up_and_names_the_period():
    lines = section(make(), "details.overview")
    assert "Cases found: 7" in lines
    assert "Searched from: 23 December 2023" in lines
    for line in ("Started by the company: 1", "Brought against the company: 3", "Criminal cases: 1"):
        assert line in lines
    assert "By category: Litigii cu profesioniştii 4, Civil 3" in lines
    assert TEXTS["en"]["details.courts_partial"] not in lines


@pytest.mark.parametrize("title", ["details.overview", "details.suing"])
def test_a_partial_court_result_is_said_next_to_the_numbers(title):
    cases = detailed_courts().model_copy(update={"partial": True})
    assert TEXTS["en"]["details.courts_partial"] in section(make(cases=cases), title)


def test_suing_parties():
    assert section(make(), "details.suing") == [
        f"{SUING}: cases: 2, latest filed on 3 February 2026",
        f"{SUING_PERSON}: cases: 1",
        TEXTS["en"]["details.suing_note"],
        TEXTS["en"]["details.appeal_note"],
    ]
    for lang, word in (("en", "creditor"), ("ro", "creditor")):
        assert word not in "".join(text.lower() for key, text in TEXTS[lang].items() if "suing" in key)
    assert "debt" in TEXTS["en"]["details.suing_note"] and "datori" in TEXTS["ro"]["details.suing_note"]


def many(count: int, more: int = 0) -> Report:
    parties = [CourtParty(f"PARTEA {n:03} SRL", 200 - n, date(2026, 1, 1)) for n in range(count)]
    return make(cases=detailed_courts(suing=parties, suing_more=more))


def test_the_command_line_lists_ten_and_the_pdf_all():
    report = many(100, more=7)
    lines = section(report, "details.suing")
    assert [line for line in lines if line.startswith("PARTEA")][-1].startswith("PARTEA 009")
    assert "More parties, not listed here: 97" in lines
    text = pdf_text(report)
    assert "PARTEA099SRL" in text and squashed("More parties, not listed here: 7") in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_creditors_in_the_own_insolvency(lang):
    lines = section(make(), "details.creditors", lang)
    assert lines[0].startswith(f"{CREDITOR}: ")
    assert TEXTS[lang]["details.creditors_note"] in lines and TEXTS[lang]["details.appeal_note"] in lines


def test_there_is_no_section_of_creditors_without_an_own_insolvency():
    titles = [part.title for part in sections(make(cases=courts()), "en")]
    assert TEXTS["en"]["details.creditors"] not in titles
    assert squashed(TEXTS["en"]["details.creditors"]) not in pdf_text(make(cases=courts()))


def test_the_command_line_lists_ten_creditors_and_the_pdf_all():
    creditors = [CourtParty(f"PARTEA {n:03} SRL", 1, None) for n in range(100)]
    report = make(cases=detailed_courts(creditors=creditors, creditors_more=7))
    assert "More parties, not listed here: 97" in section(report, "details.creditors")
    text = pdf_text(report)
    assert "PARTEA099SRL" in text and squashed("More parties, not listed here: 7") in text


@pytest.mark.parametrize(("title", "kind"), [("details.suing", "suing"), ("details.creditors", "creditors")])
def test_what_is_missing_from_a_list_is_counted(title, kind):
    missing = {f"{kind}_unnamed": 4, f"{kind}_left_out": 2}
    counts = [TEXTS["en"][f"{kind}.unnamed"].format(count=4), TEXTS["en"]["parties.left_out"].format(count=2)]
    listed = section(make(cases=detailed_courts(**missing)), title)
    assert [line for line in listed if line in counts] == counts

    empty = section(make(cases=detailed_courts(**{kind: []}, **missing)), title)
    assert empty[:3] == [TEXTS["en"]["parties.unknown"], *counts]
    assert TEXTS["en"]["report.no_flags"] not in empty


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_nobody_sues_besides_the_creditors(lang):
    cases = detailed_courts(suing=[], against=0)
    assert section(make(cases=cases), "details.suing", lang)[0] == TEXTS[lang]["suing.only_insolvency"]
    # Of courts that were checked only in part, nobody can say that.
    partial = cases.model_copy(update={"partial": True})
    said = section(make(cases=partial), "details.suing", lang)[0]
    assert said.startswith("None in what could be checked, besides" if lang == "en" else "Niciuna în ce s-a putut")


def test_a_report_from_before_the_list_of_creditors():
    old = detailed_courts(suing=[], creditors=None)
    for lang in ("ro", "en"):
        for title, number in (("details.suing", "many"), ("details.creditors", "people")):
            assert section(make(cases=old), title, lang)[0] == TEXTS[lang][f"details.not_in_report.{number}"]


@pytest.mark.parametrize("name", ["", "partial"])
def test_nobody_sues(name):
    cases = courts(partial=bool(name))
    expected = "report.no_flags.gaps" if name else "report.no_flags"
    assert section(make(cases=cases), "details.suing")[0] == TEXTS["en"][expected]


@pytest.mark.parametrize("title", ["details.overview", "details.suing"])
def test_courts_that_failed_or_were_checked_before_the_overview(title):
    assert section(make(cases=failed("courts")), title) == ["Court cases: could not be checked"]
    old = courts().model_copy(update={"overview": None})
    assert section(make(cases=old), title, "ro") == [TEXTS["ro"]["details.not_in_report.many"]]


def test_balance_sheets_that_failed_or_do_not_exist():
    for title in ("details.balance", "details.ratios"):
        assert section(make(failed("anaf_financials")), title) == ["ANAF balance sheets: could not be checked"]
        assert section(make(financials({})), title) == ["ANAF balance sheets: no data found"]


# --- Representatives and tax debts ---


def test_representatives_with_their_roles_and_the_file_date():
    english = section(make(), "details.people")
    assert english[:2] == [f"{PERSON}: administrator", "PERSOANA DOI: judicial liquidator"]
    assert any("3 December 2026" in line for line in english)
    assert section(make(), "details.people", "ro")[1] == "PERSOANA DOI: lichidator judiciar"


def test_an_unknown_role_is_shown_as_in_the_file():
    people = represented(people=[Representative(PERSON, "ROL NOU")], more=3)
    lines = section(make(people=people), "details.people")
    assert lines[:2] == [f"{PERSON}: ROL NOU", "More, not listed here: 3"]


@pytest.mark.parametrize("status", ["unavailable", "failed"])
def test_representatives_that_are_not_known(status):
    lines = section(make(people=represented(status, people=[])), "details.people")
    assert lines[0] == TEXTS["en"][f"people.{status}"]
    assert TEXTS["en"]["people.none"] not in lines


def test_representatives_that_were_never_imported():
    lines = section(make(people=represented("not_imported", people=[], file_date=None)), "details.people")
    assert lines == [TEXTS["en"]["people.not_imported"]]
    assert "import" in lines[0]


def test_a_file_that_names_nobody_and_a_partial_one():
    assert section(make(people=represented(people=[])), "details.people")[0] == TEXTS["en"]["people.none"]
    partial = section(make(people=represented("partial", people=[])), "details.people")
    assert TEXTS["en"]["people.partial"] in partial and TEXTS["en"]["people.none"] not in partial


def test_a_report_without_representatives():
    report = make()
    results = [result.model_copy(update={"representatives": None}) for result in report.results]
    lines = section(report.model_copy(update={"results": results}), "details.people", "ro")
    assert lines == [TEXTS["ro"]["details.not_in_report.people"]]


# --- In the PDF ---


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_pdf_shows_all_of_it(lang):
    report = make()
    text = pdf_text(report, lang)
    for title in TITLES[1:]:
        assert squashed(TEXTS[lang][title]) in text, title
    for name in (SUING, SUING_PERSON, CREDITOR, PERSON):
        assert squashed(name) in text
    for key in ("details.suing_note", "details.taxes_note", "ratio.debt_to_equity", "report.disclaimer"):
        assert squashed(TEXTS[lang][key]) in text, key
    for figure in ("150,000", "101,500", "1,040,000"):
        assert (figure if lang == "en" else figure.replace(",", ".")) in text


def test_hostile_names_make_a_pdf():
    hostile = "<b>@cineva</b> https://rau.example \u202eSRL #tag +40 721 000 000"
    cases = detailed_courts(suing=[CourtParty(hostile, 1, None)])
    report = make(cases=cases, people=represented(people=[Representative(hostile, hostile)]))
    assert render_pdf(report, "en").startswith(b"%PDF")


def test_characters_that_the_font_lacks_are_marked_and_not_logged(caplog):
    caplog.set_level(logging.DEBUG)
    name = "EXEMPLU \u6f22\u5b57"
    cases = detailed_courts(suing=[CourtParty(name, 1, None)])
    text = pdf_text(make(cases=cases, people=represented(people=[Representative(name, "administrator")])))
    assert text.count("EXEMPLU\u25a1\u25a1") == 2
    assert "\\u6f22" not in caplog.text and "\u6f22" not in caplog.text and "missing" not in caplog.text


def test_long_names_fit_in_the_pdf(caplog):
    caplog.set_level(logging.DEBUG)
    parties = [CourtParty(f"{n:03}" + "W" * 117, 1, date(2026, 1, 1)) for n in range(100)]
    people = [Representative(f"{n}" + "PERSOANA " * 18, "administrator") for n in range(10)]
    report = make(cases=detailed_courts(suing=parties), people=represented(people=people))
    text = pdf_text(report, "ro")
    assert text.count("W" * 5) and all(f"{n:03}WWW" in text for n in range(100))
    assert "PERSOANA" not in caplog.text and "WWW" not in caplog.text


# --- The tax status ---


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_tax_status_in_the_command_line(lang):
    texts, old = TEXTS[lang], make()

    def printed(*vat) -> str:
        report = old.model_copy(update={"results": [*old.results, *vat]})
        assert "\n".join(section(report, "section.tax", lang)) in cli._report_text(report, lang, True).replace(
            "\n- ", "\n"
        )
        return cli._report_text(report, lang, details=True)

    assert f"- {texts['fact.vat_payer']}: {texts['yes']}\n" in printed(vies())
    assert f"- {texts['fact.valid']}: {texts['yes']}\n" in printed(vies())
    assert f"- {texts['fact.valid']}: {texts['no']}\n" in printed(vies(False))
    assert f"\n{texts['vies.invalid']}\n" in printed(vies(False))

    name = f"{texts['source.vies'][0].upper()}{texts['source.vies'][1:]}"
    # In the section, and among the sources.
    assert printed(failed("vies")).count(f"- {name}: {texts['status.one.failed']}\n") == 2
    assert printed().count(f"- {name}: {texts['details.not_in_report.one']}\n") == 2
    assert texts["fact.valid"] not in printed() + printed(failed("vies"))


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_a_source_of_the_tax_status_that_was_checked_only_in_part_says_so(lang):
    texts, report = TEXTS[lang], make()
    line = f"{texts['source.vies'][0].upper()}{texts['source.vies'][1:]}: {texts['status.one.partial']}"
    partly = vies().model_copy(update={"partial": True})

    lines = section(report.model_copy(update={"results": [*report.results, partly]}), "section.tax", lang)

    assert line in lines and f"{texts['fact.valid']}: {texts['yes']}" in lines
    assert line not in section(report.model_copy(update={"results": [*report.results, vies()]}), "section.tax", lang)


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_plain_command_line_says_that_a_vat_number_is_not_valid(lang):
    report = make()
    plain = [
        cli._report_text(report.model_copy(update={"results": [*report.results, vies(valid)]}), lang, details=False)
        for valid in (True, False)
    ]
    assert [f"\n  {TEXTS[lang]['vies.invalid']}\n" in text for text in plain] == [False, True]


# --- Public contracts ---


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_contracts_in_the_command_line_and_in_the_pdf(lang):
    texts, old = TEXTS[lang], make()
    ted = tenders(contracts=11, newest=[eu_award(n) for n in range(10)])
    seap = won(newest=[award(buyer="W" * 300, value=1_000_003), award("framework", value=2_000_005)])
    report = old.model_copy(update={"results": [*old.results, seap, ted]})

    printed, pdf = cli._report_text(report, lang, details=True), pdf_text(report, lang)

    expected = [
        texts["contracts.total"].format(count=14),
        texts["contracts.values_note"],
        texts["contracts.match_note"],
        texts["tenders.total"].format(count=11),
        texts["awards.more"].format(count=1),
        texts["tenders.overlap_note"],
        texts["awards.framework"],
        "9-2026",
        "1.000.003 lei" if lang == "ro" else "1,000,003 lei",
    ]
    for text in (squashed(printed), pdf):
        for part in expected:
            assert squashed(part) in text, part
        # No total of the values.
        assert "3.000.008" not in text and "3,000,008" not in text
    assert f"(https://ted.europa.eu/{lang}/notice/-/detail/9-2026)" in printed
    links = [
        str(note.get_object()["/A"]["/URI"])
        for page in PdfReader(io.BytesIO(render_pdf(report, lang))).pages
        for note in page.get("/Annots", [])
    ]
    assert f"https://ted.europa.eu/{lang}/notice/-/detail/9-2026" in links


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_contracts_that_were_not_checked_or_are_not_in_the_report(lang):
    texts, old = TEXTS[lang], make()
    lost = old.model_copy(update={"results": [*old.results, failed("contracts"), failed("tenders")]})
    partly = old.model_copy(update={"results": [*old.results, contracts(("2026-Q3",)), tenders(partial=True)]})

    for source, title in (("contracts", "section.contracts"), ("tenders", "details.tenders")):
        name = f"{texts[f'source.{source}'][0].upper()}{texts[f'source.{source}'][1:]}"
        assert section(old, title, lang) == [texts["details.not_in_report.many"]]
        assert section(lost, title, lang) == [f"{name}: {texts['status.many.failed']}"]
        assert texts[f"{source}.none.gaps"] in section(partly, title, lang)
        for report, said in (
            (old, texts["details.not_in_report.many"]),
            (lost, texts["status.many.failed"]),
            (partly, texts["status.many.partial"]),
        ):
            assert squashed(f"{name}: {said}") in pdf_text(report, lang)
            assert f"- {name}: {said}\n" in cli._report_text(report, lang, details=False)
    # The quarters that are missing: also in the short form, and only once in the PDF.
    missing = texts["contracts.missing"].format(quarters="Q3 2026" if lang == "en" else "trim. III 2026")
    assert f"\n  {missing}\n" in cli._report_text(partly, lang, details=False)
    assert pdf_text(partly, lang).count(squashed(missing)) == 1
    # The date of the files.
    assert texts["report.file_date"].format(date="23.12.2026" if lang == "ro" else "23 December 2026") in (
        cli._report_text(partly, lang, details=False)
    )


# --- EU-funded projects ---


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_eu_projects_in_the_command_line_and_in_the_pdf(lang):
    texts, old = TEXTS[lang], make()
    listed = [project(title="W" * 300, value=1_000_003), project(title="Altul", value=2_000_005, stage="terminated")]
    report = old.model_copy(update={"results": [*old.results, eu_funds(*listed, total=12, missing=["POC"])]})

    printed, pdf = cli._report_text(report, lang, details=True), pdf_text(report, lang)

    for text in (squashed(printed), pdf):
        for part in (
            texts["details.eu_funds"],
            texts["funds.total"].format(count=12),
            texts["funds.missing"].format(programmes="POC"),
            texts["awards.more"].format(count=10),
            f"Altul: POR (regional) · {texts['stage.terminated']} · ",
            "1.000.003 lei" if lang == "ro" else "1,000,003 lei",
            "16.09.2024 (POCA, POAD)" if lang == "ro" else "16 September 2024 (POCA, POAD)",
            texts["funds.values_note"],
            texts["funds.match_note"],
        ):
            assert squashed(part) in text, part
        # No total of the values.
        assert "3.000.008" not in text and "3,000,008" not in text


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_eu_projects_that_were_not_checked_or_are_not_in_the_report(lang):
    texts, old = TEXTS[lang], make()
    lost, unclear = (
        old.model_copy(update={"results": [*old.results, result]})
        for result in (failed("eu_funds"), eu_funds(unclear=3))
    )
    name = f"{texts['source.eu_funds'][0].upper()}{texts['source.eu_funds'][1:]}"
    said = texts["funds.unclear"].format(count=3)

    assert section(old, "details.eu_funds", lang) == [texts["details.not_in_report.many"]]
    assert section(lost, "details.eu_funds", lang) == [f"{name}: {texts['status.many.failed']}"]
    assert said in section(unclear, "details.eu_funds", lang)
    for report, status in (
        (old, texts["details.not_in_report.many"]),
        (lost, texts["status.many.failed"]),
        (unclear, texts["status.many.partial"]),
    ):
        assert squashed(f"{name}: {status}") in pdf_text(report, lang)
        assert f"- {name}: {status}\n" in cli._report_text(report, lang, details=False)
    assert f"\n  {said}\n" in cli._report_text(unclear, lang, details=False)
    assert pdf_text(unclear, lang).count(squashed(said)) == 1


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_command_line_and_the_pdf_say_which_tenders_are_left_out(lang):
    texts, old = TEXTS[lang], make()
    ted = tenders(contracts=2, more=True, unmatched=3, newest=[eu_award(), eu_award(2)])
    report = old.model_copy(update={"results": [*old.results, ted]})
    name = f"{texts['source.tenders'][0].upper()}{texts['source.tenders'][1:]}"
    notes = (
        texts["tenders.total"].format(count=texts["awards.at_least"].format(count=2)),
        texts["tenders.unmatched"].format(count=3),
    )

    printed = cli._report_text(report, lang, details=False)

    assert f"- {name}: {texts['status.many.ok']}\n" in printed
    assert all(f"\n  {note}\n" in printed for note in notes)
    # Below the heading of the source, before its section.
    heading = squashed(f"{name}: {texts['status.many.ok']}{notes[0]}{notes[1]}")
    assert heading in pdf_text(report, lang)


# --- The EU sanctions list, and what must be looked up by hand ---


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_sanctions_list_in_the_command_line_and_in_the_pdf(lang):
    texts, old = TEXTS[lang], make()
    day = "08.12.2026" if lang == "ro" else "8 December 2026"

    def with_list(*result) -> Report:
        return old.model_copy(update={"results": [*old.results, *result]})

    said = texts["sanctions.one"].format(date=day)
    matched = with_list(sanctions(1, partial=True))
    late = texts["sanctions.old"].format(days=7)
    checked = texts["sanctions.checked"].format(date=day, checked="13.12.2026" if lang == "ro" else "13 December 2026")
    for details in (True, False):
        text = cli._report_text(matched, lang, details)
        for expected in (said, texts["sanctions.unsure"], texts["sanctions.people"], checked, late):
            assert text.count(expected) == 1 + details, expected
    assert f"- {texts['fact.reference']}: EU.1.99\n" in cli._report_text(matched, lang, True)
    for expected in (said, texts["sanctions.unsure"], texts["sanctions.people"], checked, late, "EU.1.99"):
        assert squashed(expected) in pdf_text(matched, lang)

    # Neither says anything of the list if it was not checked, but that.
    name = f"{texts['source.sanctions'][0].upper()}{texts['source.sanctions'][1:]}"
    for report, status in (
        (with_list(failed("sanctions")), texts["status.one.failed"]),
        (with_list(), texts["details.not_in_report.one"]),
    ):
        printed = cli._report_text(report, lang, True)
        assert printed.count(f"- {name}: {status}\n") == 2 and texts["sanctions.people"] not in printed
        written = pdf_text(report, lang)
        assert squashed(f"{name}: {status}") in written and squashed(texts["sanctions.people"]) not in written


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_no_flags_in_a_report_from_before_the_sanctions_list(lang):
    texts = TEXTS[lang]
    said = [Sentence(text=texts["summary.no_flags"], fact_ids=[])]
    now = make().model_copy(update={"results": healthy(), "sentences": said, "flags": []})
    old = now.model_copy(update={"results": healthy()[:-1]})
    stored = old.model_dump_json()

    assert f"\n- {texts['report.no_flags']}\n" in cli._report_text(now, lang, False)
    assert f"\n- {texts['report.no_flags.gaps']}\n" in cli._report_text(old, lang, False)
    assert squashed(texts["report.no_flags.gaps"]) in pdf_text(old, lang)

    # Nor does the summary say so, which was written when no source was missing.
    for written, whole in (
        (squashed(cli._report_text(now, lang, True)), True),
        (pdf_text(now, lang), True),
        (squashed(cli._report_text(old, lang, True)), False),
        (pdf_text(old, lang), False),
    ):
        assert (squashed(texts["summary.no_flags"]) in written) == whole
        assert (squashed(texts["summary.no_flags.gaps"]) in written) != whole
    assert old.model_dump_json() == stored


@pytest.mark.parametrize(
    "stored",
    [
        "None of the automatic checks raised a flag.",
        "Niciuna dintre verificările automate nu a ridicat un semnal.",
        "None of the automatic checks raised a warning flag.",
        "Niciuna dintre verificările automate nu a ridicat un semnal de avertizare.",
    ],
)
def test_the_stored_wording_of_no_flags_is_still_recognised(stored):
    """Stored reports have these very words. If the text changes, `summary_texts` must know the old ones too."""
    old = make().model_copy(update={"results": healthy()[:-1], "sentences": [Sentence(text=stored, fact_ids=[])]})

    (shown,) = summary_texts(old)

    assert shown in [texts["summary.no_flags.gaps"] for texts in TEXTS.values()]


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (
            "None of the automatic checks raised a flag.",
            "None of the automatic checks raised a warning flag.",
        ),
        (
            "Niciuna dintre verificările automate nu a ridicat un semnal.",
            "Niciuna dintre verificările automate nu a ridicat un semnal de avertizare.",
        ),
    ],
)
def test_the_old_wording_of_a_stored_summary_says_warning_flag(stored, shown):
    old = make().model_copy(update={"results": healthy(), "sentences": [Sentence(text=stored, fact_ids=[])]})

    assert summary_texts(old) == [shown]


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_register_of_pledges_is_linked_beside_the_tax_debts(lang):
    note = TEXTS[lang]["details.pledges_note"]
    assert f"{note}\nhttps://mj.rnpm.ro/\n" in cli._report_text(make(), lang, True)
    assert squashed(note) + "https://mj.rnpm.ro/" in pdf_text(make(), lang)


# --- Periods of three years ---


def history(older: list[int], live: list[int] | None = None) -> SourceResult:
    facts = financials(dict.fromkeys(older, HEALTHY_YEAR)).facts
    result = financials(dict.fromkeys(live or [], HEALTHY_YEAR))
    return result.model_copy(update={"older": Older(facts=facts, since=2008)})


def test_periods_count_back_from_the_newest_year():
    assert periods(history([2019, 2020, 2021], [2022, 2023, 2024])) == [(2022, 2024), (2019, 2021)]
    # Also when the live ones have nothing.
    assert periods(history([2017, 2018, 2019])) == [(2017, 2019)]


def test_a_period_without_balance_sheets_is_skipped():
    assert periods(history([2015, 2016], [2024, 2025])) == [(2023, 2025), (2015, 2016)]


def test_the_oldest_period_can_be_shorter():
    assert periods(history([2021, 2022], [2023, 2024, 2025])) == [(2023, 2025), (2021, 2022)]
    assert periods(history([2022], [2023, 2024, 2025])) == [(2023, 2025), (2022, 2022)]
    assert periods(history([], [2024, 2025])) == [(2024, 2025)]
    assert periods(history([])) == []


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (
            "The trade registry also lists the following, which did not raise a flag: sechestru.",
            "The trade registry also lists the following, which did not raise a warning flag: sechestru.",
        ),
        (
            "Registrul comerțului mai menționează următoarele, care nu au ridicat un semnal: sechestru.",
            "Registrul comerțului mai menționează următoarele, care nu au ridicat un semnal de avertizare: sechestru.",
        ),
    ],
)
def test_stored_statuses_that_raised_nothing_say_warning_flag(stored, shown):
    old = make().model_copy(update={"results": healthy(), "sentences": [Sentence(text=stored, fact_ids=[])]})

    assert summary_texts(old) == [shown]
