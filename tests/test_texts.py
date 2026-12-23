from datetime import date
from string import Formatter
from typing import get_args

from company_check.models import FlagCode
from company_check.texts import TEXTS, fold, format_amount, format_date


def test_both_languages_have_the_same_texts_and_placeholders():
    def shape(lang):
        return {key: {name for _, name, _, _ in Formatter().parse(text) if name} for key, text in TEXTS[lang].items()}

    assert shape("ro") == shape("en")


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
