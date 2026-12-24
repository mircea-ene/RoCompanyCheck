import pytest

from company_check.cui import InvalidCui, is_meant_as_cui, parse_cui


@pytest.mark.parametrize(
    "text",
    [
        "1590082",
        "RO1590082",
        "RO 1590082",
        "ro1590082",
        "Ro 1590082",
        "  1590082  ",
        "R O 159 0082",
        "\tRO\u00a01590082\n",
        "CUI 1590082",
        "cui: RO1590082",
        "CIF1590082",
        "C.U.I. 1590082",
        "C.I.F.: RO 1590082",
        "Cod fiscal: 1590082",
        "CUI nr. 1590082",
        "CUI nr RO1590082",
        "CUI/CIF: 1590082",
        "TVA 1590082",
        "Nr. CUI 1590082",
        "Număr CUI: RO1590082",
        "CUI numărul 1590082",
        "CIF TVA 1590082",
        "CIF/TVA nr. RO1590082",
        "Cod TVA: RO1590082",
        "Cod unic de înregistrare: 1590082",
        "COD UNIC DE INREGISTRARE nr. RO 1590082",
        "Cod unic de i\u0302nregistrare 1590082",
        "RO-1590082",
        "1.590.082",
        "1590082.",
        "-1590082",
        "\u200e1590082\u202c",
        "CUI\u2066 1590082\u2069",
    ],
)
def test_accepts_spaces_and_ro_prefix(text):
    assert parse_cui(text) == 1590082


@pytest.mark.parametrize(("text", "cui"), [("14399840", 14399840), ("19", 19), ("1000000071", 1000000071)])
def test_accepts_other_valid_numbers(text, cui):
    # "19" and "1000000071" are the shortest and longest lengths allowed.
    assert parse_cui(text) == cui


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "RO",
        "abc",
        "1",
        "12345678901",
        "0001590082",
        "1590082x",
        "CUI",
        "cod fiscal",
        "TVA",
        "TVA nr.",
        "nr. CUI",
        "nr. 1590082",
        "RORO1590082",
        "1590082RO",
        "١٥٩٠٠٨٢",
    ],
)
def test_rejects_bad_format(text):
    with pytest.raises(InvalidCui) as error:
        parse_cui(text)
    assert error.value.reason == "format"


@pytest.mark.parametrize("text", ["1590083", "RO 1590083"])
def test_rejects_wrong_check_digit(text):
    with pytest.raises(InvalidCui) as error:
        parse_cui(text)
    assert error.value.reason == "check_digit"


@pytest.mark.parametrize(
    "text",
    [
        "14399840",
        "14399841",
        "123456789012",
        "CUI: RO14399840",
        "14.399.840",
        "\u200f14399840",
        "RO 5",
        "1439984O",
        "RO1439984O",
        "CIF 1439984O",
        "l4399840",
        "CUI nr. 14399840",
        "CUI/CIF 1439984O",
        "TVA RO14399840",
        "Cod unic de înregistrare 1439984O",
        "14399840x",
    ],
)
def test_meant_as_a_cui(text):
    assert is_meant_as_cui(text)


@pytest.mark.parametrize(
    "text",
    [
        "3M ROMANIA",
        "2B INTERNATIONAL",
        "RO STAR 2000",
        "3M",
        "RO",
        "CUI",
        "CUIBUL 2000",
        "TVA CONSULT",
        "TVA",
        "NR 1 SRL",
        "CIF CONSULT",
        "365NET",
        "ALFA 14399840",
        "A 14399840",
        "14399840 SRL",
        "2000 A",
        "",
        "...",
    ],
)
def test_not_meant_as_a_cui(text):
    assert not is_meant_as_cui(text)


def test_check_digit_result_of_ten_becomes_zero():
    # Body 6: 6*2 = 12, then 120 % 11 = 10, which counts as 0.
    assert parse_cui("60") == 60
