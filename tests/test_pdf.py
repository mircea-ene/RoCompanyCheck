import io
from datetime import UTC, date, datetime

import pytest
from facts import HEALTHY_YEAR, TODAY, company, courts, financials, own_case, registry
from pypdf import PdfReader

from company_check.models import Company, Report, SourceResult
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
    expected += ["1234/3/2025", "TribunalulBUCURESTI", "Faliment", "Debitor", "funcțiune"]
    expected += [TEXTS[lang]["report.matched_by_name"], TEXTS[lang]["report.unencrypted"]]
    for value in expected:
        assert squashed(value) in text, value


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

    assert links(data) == urls
    text = squashed(" ".join(pages(data)))
    for url in urls:
        assert squashed(url) in text
    assert squashed(TEXTS["ro"]["status.failed"]) in text
    assert "3.12.2026" in text  # the date of the registry data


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

    text = squashed(
        " ".join(pages(render_pdf(make_report([company(), found.model_copy(update={"facts": facts})]), "en")))
    )

    assert squashed("TribunalulBUCURESTI · 5 May 2025") in text
    assert squashed("Shown below: 1 of 452 cases") in text
    assert squashed("Cases found: 452") in text


def test_a_case_is_not_split_between_pages():
    cases = [own_case("2025-05-05", f"{n}/3/2025") for n in range(1, 31)]

    texts = pages(render_pdf(make_report([company(), courts(*cases)]), "en"))

    assert len(texts) > 1
    for text in texts:
        titles = sum(text.count(f"Case {digit}") for digit in range(1, 10))
        # The last line of each case is there with its title.
        assert titles == text.count("Insolvency case with the company as debtor")
