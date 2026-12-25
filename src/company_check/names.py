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
# A legal form that a place or a remark can follow, at the end of the part of a name before those. "sa" and "să" are
# also words and "s.a." means "and others", so the short forms count only in capitals. SCS and SCA are left out: they
# cannot be told from "S.C." and an initial. Nor is a form what follows an initial with a dot, as in "C.A.S.A.", or a
# hyphen in a word, as in "MA-RA".
_FORM_WRITTEN = re.compile(
    r"(?<![^\W_])(?<!\b[^\W_]\.)(?<![^\W_][-\u2010\u2011])"
    r"(?:(?i:S\W{0,2}R\W{0,2}L|LIMITAT\w|AC[TȚŢ]IUNI)|S\W{0,2}A|S\W{0,2}N\W{0,2}C|R\W{0,2}A)$"
)
# More initials after it, as in "S.A.R.L.".
_MORE_INITIALS = re.compile(r"\.[^\W\d_]\b")
# The short forms can also start a word with a hyphen. SRL cannot, and has "-D" after it.
_SHORT_FORMS = ("SA", "SNC", "RA")
_JOINED = re.compile(r"[-\u2010\u2011][^\W_]")
# The state of a company, for a normalised name. More can follow, such as the same in other languages.
_STATE = re.compile(
    r"^(.+?) (SOCIETATE )?(RADIATA|SUSPENDATA|DIZOLVATA|(IN|EN) (INSOLVEN|FALIMENT|BANKRUPTCY|FAILLITE|LICHIDARE"
    r"|LIQUIDATION|DIZOLVARE|REORGANIZARE|CONCORDAT|PROCEDUR)\w*)\b"
)
# The same in a name as written, once diacritics are gone. Without a sign before it, it is one only at the very end.
_STATE_WORDS = (
    r"(RADIATA|SUSPENDATA|DIZOLVATA|IN\s+(INSOLVEN|FALIMENT|LICHIDARE|DIZOLVARE|REORGANIZARE|CONCORDAT|PROCEDUR)\w*)\b"
)
_STATE_WRITTEN = re.compile(
    rf"(\s*[,(\-\u2013\u2014]\s*(SOCIETATE\s+)?{_STATE_WORDS}|\s+(SOCIETATE\s+)?{_STATE_WORDS}\W*$)", re.IGNORECASE
)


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


def without_state(company_name: str) -> str:
    """A company's own name without its state, in any words. Unlike `without_status`, it is not for other parties.

    The registry can also write a place between the legal form and the state: "X SRL SUCEAVA (RADIATA)".
    """
    name = without_status(company_name)
    if legal_form(name):
        return name
    if before_state(name) and (start := cut_at_form(name)):
        return start
    plain = "".join(fold_upper(char)[:1] or char for char in name)
    state = _STATE_WRITTEN.search(plain)
    return name[: state.start()] if state and state.start() else name


def cut_at_form(name: str) -> str | None:
    """The name as written, up to its first legal form, whatever follows. None if it has no form that is surely one."""
    name = unicodedata.normalize("NFC", name)
    for word in re.finditer(r"[^\W_]+", name):
        start = name[: word.end()]
        if (
            _FORM_WRITTEN.search(start)
            and not _MORE_INITIALS.match(name, word.end())
            and (form := legal_form(start))
            and not (form in _SHORT_FORMS and _JOINED.match(name, word.end()))
            and search_name(start)
        ):
            return start
    return None


def up_to_form(name: str) -> str | None:
    """The name up to its legal form, if something follows it. Nothing does if a form is at the end: "X SA MEDIA SRL".

    What follows can be the state of the company, in any words, but also a part of its name.
    """
    return None if legal_form(name) else cut_at_form(name)


def before_state(name: str) -> str | None:
    """The normalised name before the state of the company, if it ends with one and has no legal form after it.

    Unlike `without_status`, this knows more states, and whatever follows them. The words can also be a part of the
    name.
    """
    state = None if legal_form(name) else _STATE.search(normalize_name(name))
    return state[1] if state else None
