from pathlib import Path

import pytest

from company_check.court_names import court_name

# Every court of the service, from the list in its WSDL.
CODES = (Path(__file__).parent / "fixtures" / "courts_names.txt").read_text().split()


@pytest.mark.parametrize(
    ("code", "name"),
    [
        ("TribunalulBUCURESTI", "Tribunalul București"),
        ("JudecatoriaSECTORUL1BUCURESTI", "Judecătoria Sectorul 1 București"),
        ("CurteadeApelPLOIESTI", "Curtea de Apel Ploiești"),
        ("CurteaMilitaradeApelBUCURESTI", "Curtea Militară de Apel București"),
        ("TribunalulMilitarTeritorialBUCURESTI", "Tribunalul Militar Teritorial București"),
        ("TribunalulComercialCLUJ", "Tribunalul Comercial Cluj"),
        ("TribunalulpentruminoriSifamilieBRASOV", "Tribunalul pentru Minori și Familie Brașov"),
        ("JudecatoriaRAMNICUVALCEA", "Judecătoria Râmnicu Vâlcea"),
        ("JudecatoriaCURTEADEARGES", "Judecătoria Curtea de Argeș"),
        ("TribunalulCARASSEVERIN", "Tribunalul Caraș-Severin"),
    ],
)
def test_court_names(code, name):
    assert court_name(code) == name


def test_every_court_of_the_service_has_a_readable_name():
    assert len(CODES) == 246
    names = {code: court_name(code) for code in CODES}
    # A code that was only split would keep its place in capitals.
    unread = {code for code, name in names.items() if any(len(w) > 1 and w.isupper() for w in name.split())}
    assert unread == set()
    assert len(set(names.values())) == len(CODES)


def test_an_unknown_court_is_split_or_left_as_it_is():
    assert court_name("JudecatoriaLOCNOU") == "Judecătoria LOCNOU"
    assert court_name("InstantaNouaCLUJ") == "InstantaNouaCLUJ"
    assert court_name("Tribunalul") == "Tribunalul"
