"""Validation of the CUI, the Romanian company identification number."""

import re
import unicodedata
from typing import Literal

_WEIGHTS = (7, 5, 3, 2, 1, 7, 5, 3, 2)
# What people write before the number.
_LABEL = r"CUI|CIF|(?:COD)?TVA|CODFISCAL|CODUNICDEINREGISTRARE"
_NUMBER = r"(?:NR|NUMAR(?:UL)?)?"
# One label or two, such as "CUI/CIF".
_PREFIX = rf"(?:{_NUMBER}(?:{_LABEL}){{1,2}}{_NUMBER})?(?:RO)?"
_CUI = re.compile(rf"{_PREFIX}([1-9][0-9]{{1,9}})")
_ONLY_DIGITS = re.compile(rf"{_PREFIX}[0-9]+")
_ONLY_PREFIX = re.compile(_PREFIX)
# One wrong character among at least 5 digits. Shorter ones, such as "365N", are more likely names.
_ONE_LETTER = re.compile(r"(?=.{6})[0-9]*[^\W\d_][0-9]*")


class InvalidCui(ValueError):
    """The text is not a CUI. `reason` tells a bad format apart from a wrong check digit."""

    def __init__(self, reason: Literal["format", "check_digit"]) -> None:
        super().__init__(f"invalid CUI: {reason}")
        self.reason = reason


def _compact(text: str) -> str:
    """Only the letters and digits: without diacritics, spaces, punctuation and invisible characters."""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFD", text)).upper()


def is_meant_as_cui(text: str) -> bool:
    """Whether the text is a CUI, even a mistyped one, and not the name of a company."""
    if _ONLY_DIGITS.fullmatch(_compact(text)):
        return True
    *before, last = [word for word in map(_compact, text.split()) if word] or [""]
    if not _ONLY_PREFIX.fullmatch("".join(before)):
        return False
    return _ONE_LETTER.fullmatch(_ONLY_PREFIX.sub("", last, count=1)) is not None


def parse_cui(text: str) -> int:
    """Return the CUI in `text` as a number, ignoring separators, a label such as "CUI:" and an optional RO prefix."""
    match = _CUI.fullmatch(_compact(text))
    if match is None:
        raise InvalidCui("format")
    digits = match[1]
    body = digits[:-1].zfill(len(_WEIGHTS))
    total = sum(int(digit) * weight for digit, weight in zip(body, _WEIGHTS, strict=True))
    if total * 10 % 11 % 10 != int(digits[-1]):
        raise InvalidCui("check_digit")
    return int(digits)
