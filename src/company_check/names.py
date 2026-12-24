"""Company names reduced to a common form, so that they can be compared however they are written."""

import re
import unicodedata

NAME_FORM = re.compile(r" (SRL D|SRL|SA|SNC|SCS|SCA|RA)$")
# What stands around names, or parts of them, in the sources.
QUOTES = re.compile("''|[\"\u201c\u201d\u201e\u00ab\u00bb]")
_INITIALS = re.compile(r"\b[^\W\d_](?: [^\W\d_]\b)+")


def fold_upper(text: str) -> str:
    """Uppercase without diacritics, whether written with a cedilla or a comma."""
    return "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char)).upper()


def normalize_name(name: str) -> str:
    """Reduce the spellings of one company's name to the same text."""
    text = " ".join(re.findall(r"[^\W_]+", fold_upper(name)))
    # First, so that "S.C. A.B." is not read as the legal form "S.C.A.".
    text = re.sub(r"^(S C|SC)\b ?", "", text)
    text = re.sub(r"\bSOCIETATEA? CU RASPUNDERE LIMITATA\b|\bS R L\b", "SRL", text)
    text = re.sub(r"\bSOCIETATEA? PE ACTIUNI\b|\bS A\b", "SA", text)
    return re.sub(r"\b(S N C|S C S|S C A|R A)\b", lambda form: form[0].replace(" ", ""), text)


def legal_form(name: str) -> str | None:
    """The legal form at the end of a name, such as "SRL", or None if it has none."""
    form = NAME_FORM.search(f" {normalize_name(name)}")
    return form[1] if form else None


def search_name(name: str) -> str:
    """The name for searching: only words of letters and digits, without the legal form, and "A.B.C." as "ABC"."""
    text = NAME_FORM.sub("", f" {normalize_name(name)}").strip()
    return _INITIALS.sub(lambda initials: initials[0].replace(" ", ""), text)
