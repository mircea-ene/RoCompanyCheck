import html
import re
from datetime import UTC, datetime

import pytest
from facts import HEALTHY_YEAR, TODAY, company, courts, financials, own_case, registry
from fakes import CUI

from company_check import messages
from company_check.models import Company, Report, SourceResult
from company_check.rules import evaluate
from company_check.summary import template_summary
from company_check.texts import TEXTS

HOSTILE = 'SC <a href="x">@someone</a> www.evil.com #tag /start $USD 0722 123 456 & \x1b\u202eCO SRL'


def make(name="EXEMPLU SRL", results=None, lang="en") -> Report:
    results = results or [
        company(name=name),
        financials({2025: HEALTHY_YEAR}),
        courts(own_case("2025-05-05")),
        registry((1048, "funcțiune"), (9001, name)),
    ]
    flags = evaluate(results, TODAY)
    return Report(
        company=Company(cui=CUI, name=name, reg_no="J40/1/1997", is_legal_entity=True),
        results=results,
        flags=flags,
        sentences=template_summary(results, flags, lang),
        created_at=datetime(2026, 12, 23, 10, tzinfo=UTC),
    )


def shown(lines) -> str:
    """What the reader sees: no tags, no entities, none of the invisible joiners."""
    return html.unescape(re.sub(r"<[^>]+>", "", "\n".join(lines))).replace("\u2060", "")


def outside_code(lines) -> str:
    return re.sub(r"<code>.*?</code>", "", "\n".join(lines))


@pytest.mark.parametrize("lang", ["ro", "en"])
def test_the_brief(lang):
    report = make(lang=lang)

    lines = messages.brief(report, lang)

    text = shown(lines)
    assert "<code>EXEMPLU SRL</code>" in lines[0]
    assert str(CUI) in text
    for flag in report.flags:
        assert TEXTS[lang][f"flag.{flag.code}.title"] in text
        assert TEXTS[lang][f"severity.{flag.severity}"] in text
    for sentence in report.sentences:
        assert sentence.text in text
    assert TEXTS[lang]["report.disclaimer"] in text
    assert ("23.12.2026" if lang == "ro" else "23 December 2026") in text


def test_source_text_is_cleaned_escaped_and_cannot_link_or_mention():
    for lines in (messages.brief(make(HOSTILE), "en"), messages.sources_view(make(HOSTILE), "en")):
        text = "\n".join(lines)
        assert "\x1b" not in text and "\u202e" not in text
        assert '<a href="x">' not in text
        rest = outside_code(lines)
        for trigger in (r"@\w", r"#\w", r"\$\w", r"\bwww\.\w", r"\.com\b", r"(?<![<\w\"/:.])/start", r"\d{3} \d{3}"):
            assert not re.search(trigger, re.sub(r'<a href="[^"]*">[^<]*</a>', "", rest)), trigger
    # Still readable.
    brief = shown(messages.brief(make(HOSTILE), "en"))
    assert "@someone" in brief and "www.evil.com" in brief and "0722 123 456" in brief


def test_the_sources_view():
    results = [
        company(),
        SourceResult(source="anaf_financials", status="failed", facts=[]),
        courts(partial=True),
        registry((1048, "funcțiune")),
    ]

    lines = messages.sources_view(make(results=results), "en")

    text = shown(lines)
    assert "Company status" not in text
    for expected in (
        "ANAF company status: checked",
        "ANAF balance sheets: could not be checked",
        "Court cases: checked only in part",
        "Trade registry statuses: checked",
        "Matched by name.",
        "Fetched over an unencrypted connection.",
        "retrieved 23 December 2026",
        "data of 23 December 2026",
        TEXTS["en"]["report.disclaimer"],
    ):
        assert expected in text, expected
    assert '<a href="https://source.example/page">source.example</a>' in "\n".join(lines)


def test_a_page_is_listed_once_though_each_fact_has_its_own_time():
    result = company()
    facts = [
        fact.model_copy(update={"retrieved_at": datetime(2026, 12, 23, 10, 0, 0, n, tzinfo=UTC)})
        for n, fact in enumerate(result.facts)
    ]

    lines = messages.sources_view(make(results=[result.model_copy(update={"facts": facts})]), "en")

    assert sum("<a href=" in line for line in lines) == 1


def test_long_texts_are_split_between_lines():
    statuses = [(2000 + n, f"stare {n} " + "😀 cuvânt & <x> " * 30) for n in range(30)]
    report = make("N" * 9000, results=[company(), registry(*statuses)])

    for lines in (messages.brief(report, "en"), messages.sources_view(report, "en")):
        parts = messages.split(lines)
        for part in parts:
            visible = html.unescape(re.sub(r"<[^>]+>", "", part))
            assert len(visible.encode("utf-16-le")) // 2 <= 4096
            for tag in ("code", "a", "b"):
                assert len(re.findall(rf"<{tag}[ >]", part)) == part.count(f"</{tag}>")
        assert "\n".join(parts) == "\n".join(lines)


def test_callback_data_is_short_and_checked():
    data = messages.callback_data("unwatch", 9999999999, "ro", messages.stamp(make()))
    assert len(data.encode()) < 64

    assert messages.parse_callback("pdf:14399840:en") == ("pdf", 14399840, "en", 0)
    assert messages.parse_callback("lang:0:ro") == ("lang", 0, "ro", 0)
    assert messages.parse_callback("watch:14399840:en:1765000000000001") == ("watch", 14399840, "en", 1765000000000001)
    for bad in (
        None,
        "",
        "pdf:14399840",
        "pdf:14399841:en",
        "pdf:0:en",
        "drop:14399840:en",
        "pdf:14399840:de",
        "pdf:14399840:en:1",
        "watch:14399840:en",
        "watch:14399840:en:x",
        "pdf:RO14399840:en",
        "pdf: 14399840:en",
    ):
        assert messages.parse_callback(bad) is None, bad
