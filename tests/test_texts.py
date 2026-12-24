from datetime import date
from string import Formatter
from typing import get_args

import pytest

from company_check.models import FlagCode
from company_check.texts import TEXTS, VOCABULARY, fold, format_amount, format_date, percent_change, short_amount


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


@pytest.mark.parametrize(
    ("amount", "romanian", "english"),
    [
        (0, "0 lei", "0 lei"),
        (950, "950 lei", "950 lei"),
        (9_999, "9.999 lei", "9,999 lei"),
        (10_000, "10 mii lei", "10 thousand lei"),
        (90_550, "90,6 mii lei", "90.6 thousand lei"),
        (999_949, "999,9 mii lei", "999.9 thousand lei"),
        # Never "1.000 mii".
        (999_950, "1 mil. lei", "1 mn lei"),
        (2_500_000, "2,5 mil. lei", "2.5 mn lei"),
        (9_994_999, "9,99 mil. lei", "9.99 mn lei"),
        (9_995_000, "10 mil. lei", "10 mn lei"),
        (370_653_210, "370,7 mil. lei", "370.7 mn lei"),
        (999_950_000, "1 mld. lei", "1 bn lei"),
        (8_705_000_000, "8,71 mld. lei", "8.71 bn lei"),
        (1_234_500_000_000, "1.234,5 mld. lei", "1,234.5 bn lei"),
        (-12_340_000, "\u221212,3 mil. lei", "\u221212.3 mn lei"),
        (-5, "\u22125 lei", "\u22125 lei"),
        # A float would make 1 of it.
        (1_005_000_000, "1,01 mld. lei", "1.01 bn lei"),
    ],
)
def test_rounded_amounts(amount, romanian, english):
    assert short_amount(amount, "ro") == romanian
    assert short_amount(amount, "en") == english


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
