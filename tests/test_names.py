import pytest

from company_check.names import before_state, search_name, up_to_form, without_state, without_status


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


@pytest.mark.parametrize(
    ("written", "name"),
    [
        ("EXEMPLU S.R.L. - ÎN CONCORDAT PREVENTIV", "EXEMPLU S.R.L."),
        ("EXEMPLU SA, orice urmează", "EXEMPLU SA,"),
        ("EXEMPLU SOCIETATE PE ACȚIUNI RADIATĂ", "EXEMPLU SOCIETATE PE ACȚIUNI"),
        # With a legal form at the end, nothing follows the name.
        ("EXEMPLU SRL", None),
        ("EXEMPLU SA MEDIA SRL", None),
        ("CONSULTANȚĂ ÎN INSOLVENȚĂ SRL", None),
        # These only look like a legal form, or have no name before it.
        ("EXEMPLU sa fie bine", None),
        ("MA-RA EXEMPLU", None),
        ("EXEMPLU SA-MA", None),
        ("SRL EXEMPLU", None),
        ("EXEMPLU - RADIATĂ", None),
    ],
)
def test_a_name_up_to_its_legal_form(written, name):
    found = up_to_form(written)
    assert (found and search_name(found)) == (name and search_name(name))


@pytest.mark.parametrize(
    ("written", "name"),
    [
        ("Exemplu Țesături - RADIATĂ", "EXEMPLU TESATURI"),
        ("EXEMPLU, societate în dizolvare", "EXEMPLU"),
        ("EXEMPLU S.C.S. SUSPENDATĂ", "EXEMPLU SCS"),
        ("EXEMPLU RADIATĂ SRL", None),
        ("CONSULTANȚĂ ÎN INSOLVENȚĂ SRL", None),
        ("EXEMPLU ÎN CONSTRUCȚII", None),
        ("RADIATĂ", None),
        ("EXEMPLU RADIATOARE", None),
        ("EXEMPLU", None),
    ],
)
def test_a_name_before_a_state(written, name):
    assert before_state(written) == name


@pytest.mark.parametrize(
    ("written", "name"),
    [
        ("EXEMPLU SRL", "EXEMPLU SRL"),
        ("EXEMPLU SRL - ÎN INSOLVENȚĂ", "EXEMPLU SRL"),
        ("EXEMPLU SRL - ÎN DIZOLVARE", "EXEMPLU SRL"),
        ("EXEMPLU SRL SUCEAVA (RADIATA)", "EXEMPLU SRL"),
        ("EXEMPLU SCS ÎN DIZOLVARE", "EXEMPLU SCS"),
        # The last dot goes too, which changes nothing in a search.
        ("S.C. EXEMPLU S.A. - ÎN INSOLVENȚĂ, IN INSOLVENCY", "S.C. EXEMPLU S.A"),
        ("EXEMPLU-COOP (RADIATĂ)", "EXEMPLU-COOP"),
        ("EXEMPLU RADIATĂ", "EXEMPLU"),
        # Not a state, or not surely one: the name stays whole, so that no other company's cases are found.
        ("EXEMPLU SRL SUCEAVA", "EXEMPLU SRL SUCEAVA"),
        ("EXEMPLU RADIATĂ SRL", "EXEMPLU RADIATĂ SRL"),
        ("EXEMPLU ÎN DIZOLVARE CONSULT SRL", "EXEMPLU ÎN DIZOLVARE CONSULT SRL"),
        ("ASOCIAȚIA EXEMPLU ÎN PROCEDURI CIVILE", "ASOCIAȚIA EXEMPLU ÎN PROCEDURI CIVILE"),
        ("EXEMPLU RADIATOARE", "EXEMPLU RADIATOARE"),
        ("RADIATĂ", "RADIATĂ"),
    ],
)
def test_without_state(written, name):
    assert without_state(written) == name
