import pytest

from company_check.cui import InvalidCui, parse_cui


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
        "-1590082",
        "15.90082",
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


def test_check_digit_result_of_ten_becomes_zero():
    # Body 6: 6*2 = 12, then 120 % 11 = 10, which counts as 0.
    assert parse_cui("60") == 60
