import pytest

from company_check.names import search_name, without_status


@pytest.mark.parametrize(
    "written",
    [
        "Alfa Țesături SRL",
        "S.C. ALFA ŢESĂTURI S.R.L.",
        'SC "ALFA-TESATURI" SRL-D',
        "alfa tesaturi",
        "Alfa  Tesaturi, Societate cu răspundere limitată",
    ],
)
def test_spellings_of_one_name(written):
    assert search_name(written) == "ALFA TESATURI"


@pytest.mark.parametrize("written", ["A.B.C. Construct", "A B C CONSTRUCT SRL", "ABC construct SA"])
def test_initials_are_one_word(written):
    assert search_name(written) == "ABC CONSTRUCT"


@pytest.mark.parametrize(
    ("written", "expected"),
    [("ALFA B", "ALFA B"), ("ALFA 2 B 3", "ALFA 2 B 3"), ("SRL", ""), ("S.C. S.R.L.", ""), ("%_\\ '", ""), ("", "")],
)
def test_what_is_left_of_a_name(written, expected):
    assert search_name(written) == expected


@pytest.mark.parametrize(
    ("written", "name"),
    [
        ("EXEMPLU SRL - ÎN INSOLVENȚĂ", "EXEMPLU SRL"),
        ("EXEMPLU SRL ÎN LICHIDARE", "EXEMPLU SRL"),
        ("EXEMPLU SA - societate în faliment", "EXEMPLU SA"),
        ('SC "EXEMPLU" SRL (în reorganizare judiciară)', "SC EXEMPLU SRL"),
        ("Exemplu Țesături SRL", "Exemplu Țesături SRL"),
        # Words of the name itself, before its legal form.
        ("CONSULTANȚĂ ÎN INSOLVENȚĂ SRL", "CONSULTANȚĂ ÎN INSOLVENȚĂ SRL"),
        ("ÎN LICHIDARE", "ÎN LICHIDARE"),
    ],
)
def test_the_state_of_a_company_is_not_part_of_its_name(written, name):
    assert without_status(written) == name
