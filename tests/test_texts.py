from datetime import date
from string import Formatter
from typing import get_args

import pytest

from company_check.models import FlagCode
from company_check.texts import TEXTS, VOCABULARY, fold, format_amount, format_date, lei, percent_change


def test_both_languages_have_the_same_texts_and_placeholders():
    def shape(lang):
        return {key: {name for _, name, _, _ in Formatter().parse(text) if name} for key, text in TEXTS[lang].items()}

    assert shape("ro") == shape("en")


def test_status_words_are_in_no_vocabulary():
    """The words Claude may use must never grow to include these."""
    forbidden = (
        "not no never without active inactive insolvent bankrupt court case vat safe risk because over about by zero "
        "nu fără activă inactivă insolventă faliment dosar tva sigură risc deoarece peste aproximativ zero minus "
        "ridicat ridicată ajuns ajungând mare mic high low large small good bad came"
    ).split()
    for vocabulary in VOCABULARY.values():
        words = {word for phrase in vocabulary.nouns for word in phrase.split()}
        words |= vocabulary.other | vocabulary.rise | vocabulary.fall
        assert not words & set(forbidden)


def test_every_flag_has_its_texts():
    for texts in TEXTS.values():
        for code in get_args(FlagCode):
            assert all(texts[key] for key in (f"flag.{code}.title", f"flag.{code}.explanation", f"summary.{code}"))


def test_romanian_uses_letters_with_a_comma_below():
    assert not set("".join(TEXTS["ro"].values())) & set("şţŞŢ")


def test_fold_ignores_case_and_both_spellings_of_diacritics():
    assert fold("INSOLVENŢĂ") == fold("insolvență") == "insolventa"


def test_formats():
    assert format_amount(-1234567, "en") == "-1,234,567"
    assert format_amount(-1234567, "ro") == "-1.234.567"
    assert format_date(date(2025, 3, 5), "en") == "5 March 2025"
    assert format_date(date(2025, 3, 5), "ro") == "05.03.2025"


def test_a_bad_cui_is_told_that_a_name_works_too():
    assert "name" in TEXTS["en"]["cui.format"] and "nume" in TEXTS["ro"]["cui.format"]


def test_amounts_are_whole():
    assert lei(1_005_000_001, "ro") == "1.005.000.001 lei" and lei(1_005_000_001, "en") == "1,005,000,001 lei"
    assert lei(-12_340, "ro") == "\u221212.340 lei" and lei(0, "en") == "0 lei"


@pytest.mark.parametrize(
    ("before", "after", "text"),
    [
        (100, 97, "\u22123%"),
        (100, 194, "+94%"),
        (100, 100, "0%"),
        (1000, 1004, "0%"),
        (1000, 996, "0%"),
        (1000, 1005, "+1%"),
        (1000, 995, "\u22121%"),
        (100, 0, "\u2212100%"),
        # Equity can fall below zero.
        (100, -50, "\u2212150%"),
        (100, 1099, "+999%"),
        (1000, 10_994, "+999%"),
        (1000, 10_995, ">999%"),
        (1, 10**15, ">999%"),
        (1, -(10**15), "<\u2212999%"),
        # Nothing can be compared with these.
        (0, 100, None),
        (-100, 100, None),
        (-100, -50, None),
        (None, 100, None),
        (100, None, None),
    ],
)
def test_changes_in_percent(before, after, text):
    assert percent_change(before, after, "en") == text


@pytest.mark.parametrize(
    ("before", "after", "limit", "text"),
    [
        # "Down by more than 30%" must not stand beside "\u221230%".
        (1000, 696, 30, "\u221230,4%"),
        (10_000, 6_996, 30, "\u221230,1%"),
        (1000, 700, 30, "\u221230%"),
        (1000, 704, 30, "\u221230%"),
        (1000, 694, 30, "\u221231%"),
        (1000, 696, None, "\u221230%"),
        (1000, 1304, 30, "+30%"),
        # Only what is gone has fallen by all of it.
        (1000, 4, None, "\u221299,6%"),
        (100_000, 1, None, "\u221299,9%"),
        (1000, -4, None, "\u2212100,4%"),
        (100_000, -1, None, "\u2212100,1%"),
        (1000, 0, None, "\u2212100%"),
    ],
)
def test_a_rounded_change_contradicts_no_limit(before, after, limit, text):
    assert percent_change(before, after, "ro", limit) == text
    assert percent_change(before, after, "en", limit) == text.replace(",", ".")


def test_what_is_not_in_a_report_agrees_with_its_source_in_romanian():
    texts = TEXTS["ro"]
    assert texts["details.not_in_report.one"].startswith("Nu apare în")
    assert texts["details.not_in_report.many"] == (
        "Nu apar în acest raport. Verificați din nou compania pentru a le vedea."
    )
    assert texts["gaps.missing"] == (
        "Lipsește din acest raport: {sources}. Verificați din nou compania pentru a vedea rezultatul."
    )


def test_the_start_names_the_later_sources():
    for lang, lines in {
        "ro": ("🏗 contractele publice și proiectele europene", "🇪🇺 lista de sancțiuni a UE (după nume)"),
        "en": ("🏗 public contracts and EU-funded projects", "🇪🇺 the EU sanctions list (by name)"),
    }.items():
        assert "\n".join(lines) + "\n\n/check" in TEXTS[lang]["bot.start"]


def test_the_wording_of_the_tax_status_and_of_the_register_of_pledges():
    ro, en = TEXTS["ro"], TEXTS["en"]
    assert ro["fact.vat_split"] == "Plata defalcată a TVA (split TVA)"
    # ANAF: "figurează în Registrul RO e-Factura".
    assert ro["fact.e_invoice"] == "Înscrisă în Registrul RO e-Factura"
    assert en["fact.e_invoice"] == "Listed in the RO e-Factura (e-invoicing) register"
    assert ro["funds.covered"] == "Programe verificate, cu data fiecărei liste, așa cum a fost publicată: {lists}"
    for key in ("details.pledges_note", "pledges.note"):
        assert "site-ul cere o verificare anti-robot" in ro[key]
        assert "the site has an anti-robot check" in en[key]
