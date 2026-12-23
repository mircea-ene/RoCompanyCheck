"""Validation of the CUI, the Romanian company identification number."""

import re
from typing import Literal

_WEIGHTS = (7, 5, 3, 2, 1, 7, 5, 3, 2)
_CUI = re.compile(r"(?:RO)?([1-9][0-9]{1,9})", re.IGNORECASE)


class InvalidCui(ValueError):
    """The text is not a CUI. `reason` tells a bad format apart from a wrong check digit."""

    def __init__(self, reason: Literal["format", "check_digit"]) -> None:
        super().__init__(f"invalid CUI: {reason}")
        self.reason = reason


def parse_cui(text: str) -> int:
    """Return the CUI in `text` as a number, ignoring spaces and an optional RO prefix."""
    match = _CUI.fullmatch("".join(text.split()))
    if match is None:
        raise InvalidCui("format")
    digits = match[1]
    body = digits[:-1].zfill(len(_WEIGHTS))
    total = sum(int(digit) * weight for digit, weight in zip(body, _WEIGHTS, strict=True))
    if total * 10 % 11 % 10 != int(digits[-1]):
        raise InvalidCui("check_digit")
    return int(digits)
