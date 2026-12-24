"""Which names of parties in court cases may be shown: those of companies and institutions, never of people.

A name counts only if it shows a legal form or starts with the word for an institution. Whatever else it says must
fit that. In doubt the name is not shown.
"""

import re
import unicodedata

from company_check.court_names import is_place
from company_check.names import QUOTES, fold_upper
from company_check.texts import printable

# Longer names mostly hold more than a name.
_MAX_LENGTH = 120

_PREFIX = re.compile(r"\W*(?:S\.?\s?C\b\.?\s*)?")
# The forms that are not part of a person's name in any spelling.
_SURE_FORM = (
    r"S\.?\s?R\.?\s?L\b\.?(?:\s?-?\s?D\b\.?)?|S\.?\s?N\.?\s?C\b\.?|S\.?\s?C\.?\s?S\b\.?|S\.?\s?C\.?\s?A\b\.?"
    r"|SOCIETATEA?\s(?:CU\sRASPUNDERE\sLIMITATA|PE\sACTIUNI|IN\sNUME\sCOLECTIV|IN\sCOMANDITA(?:\sSIMPLA|\sPE\sACTIUNI)?)\b"
    r"|REGIE\sAUTONOMA\b|G\.?M\.?B\.?H\b\.?|LTD\b\.?|LIMITED\b|LLC\b\.?|KFT\b\.?|SARL\b"
)
# These may be: they count only in capitals or with dots, and `RA` only with dots.
_SHORT_FORM = r"S\.?\s?A\b\.?|R\.\s?A\b\.?|S\.?\s?P\.?\s?A\b\.?|A\.?\s?G\b\.?|B\.?V\b\.?|N\.?V\b\.?"
_FORM = re.compile(rf"(?<![\w.])(?:(?P<sure>{_SURE_FORM})|(?P<short>{_SHORT_FORM}))(?!\w)")
# Where the party's own name ends, and who acts for it, its address or its registration follows.
_AFTER_NAME = re.compile(
    r"(?:\b|(?<=SRL)|(?<=\WSA))PRIN\b|\b(?:REPREZ(?!ENTANT\w*\sAL?\b|ENTAREA)\w*|CU\s(?:SED|DOM)\w*|(?:LA\s)?SEDIUL?\b(?!\sCENTRAL)"
    r"|LA\s(?:S\.?C\.?A\b|CAB|AV\b|BEJ)|C\.?U\.?I\b|C\.?I\.?F\b|COD\sFISCAL|J\s?\d|SCOS\w*\sDIN)"
)
# What may follow the form: nothing, a place, or something about the company itself. It is not shown.
_AFTER_FORM = re.compile(
    r"(?:(?:AFLATA\s|SOCIETATE\s)?(?:IN|SUB)\s(?:JUDICIAL\s)?"
    r"(?:INSOLVENTA|FALIMENT|REORGANIZARE|LICHIDARE|DIZOLVARE|PROCEDURA)|SUCURSALA|FILIALA|PUNCT\sDE\sLUCRU|FOSTA?)\b"
)
_AROUND = " ,.;()-\u2013\u2014"
_INSTITUTION = re.compile(
    r"\W*(?:"
    r"MINISTERUL|AGENTIA|DIRECTIA|ADMINISTRATIA|PRIMARIA|MUNICIPIUL|ORASUL|COMUNA|JUDETUL|CONSILIUL|AUTORITATEA"
    r"|INSPECTORATUL|CASA\s(?:DE|JUDETEANA|NATIONALA)|BANCA|SPITALUL|UNIVERSITATEA|REGIA|ASOCIATIA|FUNDATIA|SINDICATUL"
    r"|UNIUNEA|FEDERATIA|CONFEDERATIA|(?:COMPANIA|SOCIETATEA)\sNATIONALA|INSTITUTUL|INSTITUTIA"
    r"|UNITATEA\sADMINISTRATIV|UAT|GARDA|OFICIUL|LICEUL|COLEGIUL|SCOALA|PAROHIA|COOPERATIVA|OCOLUL\sSILVIC|OBSTEA"
    r"|COMPOSESORATUL|PENITENCIARUL|PARCHETUL|CAMERA\sDE|FONDUL|CENTRUL|SERVICIUL|COMISARIATUL|POLITIA"
    r")\s+\w|\W*STATUL\sROMAN\b"
)
# A person's business or practice, someone who acts for another, or more than one party.
_REFUSED = re.compile(
    r"\b(?:P\.?F\.?A|P\.?F|I\.?\s?I|I\.?\s?F|A\.?F|C\.?M\.?I|C\.?I\.?[IA]|B\.?E\.?J\.?A?|PERSOANA\sFIZICA|INDIVIDUAL\w*|FAMILIAL\w*"
    r"|CABINET\w*|BIROU\w*|EXECUTOR\w*|NOTAR\w*|AVOCAT\w*|AV|CAB|S\.?P\.?R\.?L|I\.?P\.?U\.?R\.?L|INSOLVENTA|LICHIDATOR\w*"
    r"|ADMINISTRATOR\w*|MANDATAR\w*|REPREZENTA\w*|IMPUTERNICIT\w*|CURATOR\w*|MOSTENITOR\w*|SUCCESOR\w*|DEFUNCT\w*"
    r"|DEBIT\w*|CREDITORUL\w*|CESION\w*|PRELUA\w*|ABSORB\w*|FOST[AI]?|CATRE|SOTI\w*|SOTUL|MEMBR\w*|IN\sNUMELE|IN\sCALITATE|PRIMAR|DIRECTOR|PRESEDINTE|DOMICILIAT\w*|LUI|ANONIM\w*|X{2,})\b"
)
# Words that say what one party is to another. The names of companies do without them.
_RELATION = re.compile(r"\b(?:AL|LA|IN|CU|DIN|PENTRU|PTR?|SUBROG\w*|ADM|DEB|CREDITOR)\b")
# Also what belongs to an address, and a bracket that is not closed.
_LEFT_OUT = re.compile(r"[*_@\[\]\u2026]|\.\s?\.|\bN[Rr]\b|\([^)]*$")
# "Şi" in the name of one company, such as "Alfa şi Asociaţii".
_AND_IN_NAME = re.compile(r"\sSI\s(?:FII|FIII|FIUL|FIICA|ASOCIATII|PARTENERII)\b")
_AND = re.compile(r"\sSI\s")
# What an institution deals with, or whose it is, in the genitive.
_AND_OF_INSTITUTION = re.compile(
    r"(?:,|\sSI)\s(?:A\s|AL\s|DE\s|PENTRU\s|PROTECTIA\s|SIGURANTA\s)*"
    r"(?:TAXE|IMPOZITE|PUBLICITATE|REGLEMENTARE|ADMINISTRARE|CONTROL|INDUSTRIE|TEHNOLOGIE|DEZVOLTARE|INTERVENTIE"
    r"|PODURI|TINERET|\w+(?:LOR|ULUI|RII|TIEI))\b"
)
_SEVERAL = re.compile(r"[,;/+]|\s[-\u2013\u2014]\s")


def _is_about_company(rest: str) -> bool:
    return not rest or is_place(rest) or _AFTER_FORM.match(rest) is not None


def _of_company(name: str, plain: str) -> str | None:
    """The name up to its legal form."""
    start = _PREFIX.match(plain).end()
    for form in _FORM.finditer(plain, start):
        if form["short"] and name[form.start() : form.end()].upper() != name[form.start() : form.end()]:
            # "S.p.A." is written so.
            if not re.fullmatch(r"S\.\s?p\.\s?A\.?", name[form.start() : form.end()]):
                continue
        own = plain[start : form.start()].rstrip(" ,-")
        # A word, and not only initials, which may stand for a name that was left out.
        if not re.search(r"\w\w", own) or not _is_about_company(plain[form.end() :].strip(_AROUND)):
            continue
        if _AND.search(_AND_IN_NAME.sub(" ", own)) or _SEVERAL.search(own) or _RELATION.search(own):
            return None
        return name[: form.end()]
    return None


def _of_institution(name: str, plain: str) -> str | None:
    if not _INSTITUTION.match(plain):
        return None
    # Of the same length, so that a position stays the same.
    rest = _AND_OF_INSTITUTION.sub(lambda found: "x" * len(found[0]), plain)
    if _AND.search(rest):
        return None
    if several := re.search(r"[,;/+()]|\s[-\u2013\u2014]|[-\u2013\u2014]\s", rest):
        # Only a part of the same institution may follow. The first name says enough.
        if not _INSTITUTION.match(plain, several.end()):
            return None
        return name[: several.start()]
    # A union often sues for its members, who are then named.
    if plain.lstrip().startswith("SINDICATUL") and re.search(r"\bPENTRU\b", plain):
        return None
    return name


def entity_name(written: str) -> str | None:
    """The name of a company or an institution as the court writes it, or None if it may be anything else.

    Without quotes, control characters, status, and who acts for the party.
    """
    name = " ".join(QUOTES.sub(" ", printable(unicodedata.normalize("NFC", written))).split())
    # One character for one, so that a position in the folded name is the same position in the name.
    plain = "".join(fold_upper(char)[:1] or char for char in name)
    if after := _AFTER_NAME.search(plain):
        name = name[: after.start()]
    name = name.rstrip(" ,;(-\u2013\u2014")
    plain = plain[: len(name)]
    around = len(name) - len(name.lstrip(" ,.;-\u2013\u2014"))
    name, plain = name[around:], plain[around:]
    shown = _of_company(name, plain) or _of_institution(name, plain)
    if not shown or len(shown) > _MAX_LENGTH:
        return None
    if _REFUSED.search(plain[: len(shown)]) or _LEFT_OUT.search(shown):
        return None
    return shown
