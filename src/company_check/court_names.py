"""The names of the courts as people write them, from the codes of the court service, such as
"JudecatoriaSECTORUL1BUCURESTI"."""

# The longer of two that start alike comes first.
_KINDS = {
    "CurteaMilitaradeApel": "Curtea Militară de Apel",
    "CurteadeApel": "Curtea de Apel",
    "TribunalulMilitarTeritorial": "Tribunalul Militar Teritorial",
    "TribunalulMilitar": "Tribunalul Militar",
    "TribunalulComercial": "Tribunalul Comercial",
    "TribunalulpentruminoriSifamilie": "Tribunalul pentru Minori și Familie",
    "Tribunalul": "Tribunalul",
    "Judecatoria": "Judecătoria",
}

# Every place in the list of the service's courts, separated by "|". The code of a place is its name without
# diacritics, spaces and hyphens.
_PLACES = """
Adjud|Agnita|Aiud|Alba|Alba Iulia|Aleșd|Alexandria|Arad|Argeș|Avrig|Babadag|Bacău|Baia de Aramă|Baia Mare|Băilești|
Bălcești|Balș|Bârlad|Beclean|Beiuș|Bicaz|Bihor|Bistrița|Bistrița-Năsăud|Blaj|Bolintin-Vale|Botoșani|Bozovici|Brad|
Brăila|Brașov|Brezoi|Buftea|Buhuși|București|Buzău|Calafat|Călărași|Câmpeni|Câmpina|Câmpulung|Câmpulung Moldovenesc|
Caracal|Caransebeș|Caraș-Severin|Carei|Chișineu-Criș|Cluj|Cluj-Napoca|Constanța|Corabia|Cornetu|Costești|Covasna|
Craiova|Curtea de Argeș|Dâmbovița|Darabani|Dej|Deta|Deva|Dolj|Dorohoi|Drăgășani|Dragomirești|Drobeta-Turnu Severin|
Făgăraș|Făget|Fălticeni|Făurei|Fetești|Filiași|Focșani|Găești|Galați|Gheorgheni|Gherla|Giurgiu|Gorj|Gura Humorului|
Gurahonț|Harghita|Hârlău|Hârșova|Hațeg|Horezu|Huedin|Hunedoara|Huși|Ialomița|Iași|Ilfov|Ineu|Însurăței|
Întorsura Buzăului|Jibou|Lehliu Gară|Liești|Lipova|Luduș|Lugoj|Măcin|Mangalia|Maramureș|Marghita|Medgidia|Mediaș|
Mehedinți|Miercurea Ciuc|Mizil|Moinești|Moldova Nouă|Moreni|Motru|Murgeni|Mureș|Năsăud|Neamț|Negrești-Oaș|Novaci|
Odorheiu Secuiesc|Olt|Oltenița|Onești|Oradea|Orăștie|Oravița|Orșova|Panciu|Pășcani|Pătârlagele|Petroșani|
Piatra-Neamț|Pitești|Ploiești|Podu Turcului|Pogoanele|Prahova|Pucioasa|Răcari|Rădăuți|Răducăneni|Râmnicu Sărat|
Râmnicu Vâlcea|Reghin|Reșița|Roman|Roșiori de Vede|Rupea|Sălaj|Săliște|Salonta|Sânnicolau Mare|Satu Mare|Săveni|
Sebeș|Segarcea|Sfântu Gheorghe|Sibiu|Sighetu Marmației|Sighișoara|Șimleu Silvaniei|Sinaia|Slatina|Slobozia|
Șomcuta Mare|Strehaia|Suceava|Târgoviște|Târgu Bujor|Târgu Cărbunești|Târgu Jiu|Târgu Lăpuș|Târgu Mureș|Târgu Neamț|
Târgu Secuiesc|Târnăveni|Tecuci|Teleorman|Timiș|Timișoara|Toplița|Topoloveni|Tulcea|Turda|Turnu Măgurele|Urziceni|
Vâlcea|Vălenii de Munte|Vânju Mare|Vaslui|Vatra Dornei|Videle|Vișeu de Sus|Vrancea|Zalău|Zărnești|Zimnicea
"""

_PLAIN = str.maketrans("ĂÂÎȘȚ", "AAIST", " -")


def _code(place: str) -> str:
    return place.upper().translate(_PLAIN)


_PLACES_BY_CODE = {_code(place): place for place in (name.strip() for name in _PLACES.split("|"))}
# The service writes these with the article.
_PLACES_BY_CODE |= {
    "ODORHEIULSECUIESC": "Odorheiu Secuiesc",
    "SANNICOLAULMARE": "Sânnicolau Mare",
    "SIMLEULSILVANIEI": "Șimleu Silvaniei",
}
_PLACES_BY_CODE |= {f"SECTORUL{number}BUCURESTI": f"Sectorul {number} București" for number in range(1, 7)}


def is_place(name: str) -> bool:
    """Whether a name in capitals and without diacritics is that of a place with a court."""
    return name.translate(_PLAIN) in _PLACES_BY_CODE


def court_name(code: str) -> str:
    """The court's readable name. An unknown place keeps its code, and an unknown kind of court the whole code."""
    for prefix, kind in _KINDS.items():
        if code.startswith(prefix) and (place := code.removeprefix(prefix)):
            return f"{kind} {_PLACES_BY_CODE.get(place.upper(), place)}"
    return code
