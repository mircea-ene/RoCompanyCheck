"""Company names reduced to a common form, so that they can be compared however they are written."""

import re
import unicodedata

NAME_FORM = re.compile(r" (SRL D|SRL|SA|SNC|SCS|SCA|RA)$")
_INITIALS = re.compile(r"\b[^\W\d_](?: [^\W\d_]\b)+")
# The company's own status at the end of its name as written, once diacritics are gone.
_OWN_STATUS = re.compile(
    r"[\s,(\-\u2013\u2014]+(SOCIETATE\s+)?IN\s+(JUDICIAL\s+)?(INSOLVENTA|INSOLVENCY|FALIMENT|REORGANIZARE|LICHIDARE|PROCEDURA)"
    r"(\s+(DE|INSOLVENTA|REORGANIZARE|FALIMENT|JUDICIARA|SIMPLIFICATA|GENERALA))*[\s).]*$",
    re.IGNORECASE,
)
# What stands around names, or parts of them.
_QUOTES = re.compile("''|[\"\u201c\u201d\u201e\u00ab\u00bb]")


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


def without_status(company_name: str) -> str:
    """The name as written, without quotes and without a status such as "- in insolventa" at its end."""
    name = " ".join(_QUOTES.sub(" ", unicodedata.normalize("NFC", company_name)).split())
    # One character for one, so that a position in the folded name is the same position in the name.
    plain = "".join(fold_upper(char)[:1] or char for char in name)
    status = _OWN_STATUS.search(plain)
    return name[: status.start()] if status else name
