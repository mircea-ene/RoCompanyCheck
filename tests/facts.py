"""Builders of source results for the tests of rules and summaries."""

from datetime import UTC, date, datetime

from company_check.models import (
    Award,
    Awards,
    CaseKey,
    CategoryCount,
    CourtOverview,
    CourtParty,
    Fact,
    Older,
    Project,
    Projects,
    Representative,
    Representatives,
    SourceResult,
)

TODAY = date(2026, 12, 23)


def fact(source: str, key: str, value, number: int | None = None, as_of: date = TODAY) -> Fact:
    return Fact(
        id=f"{source}.{key}" if number is None else f"{source}.{key}.{number}",
        key=key,
        value=value,
        source=source,
        source_url="https://source.example/page",
        retrieved_at=datetime(2026, 12, 23, 10, tzinfo=UTC),
        as_of=as_of,
    )


def company(**values) -> SourceResult:
    values = {
        "name": "EXEMPLU SRL",
        "registration_status": "INREGISTRAT din data 23.10.1997",
        "registration_date": "1997-10-23",
        "vat_payer": True,
        "inactive": False,
        "address": "STR. SECRETA 9",
    } | values
    # As from the source, a blank value is no fact.
    values = {key: value for key, value in values.items() if value is not None}
    return SourceResult(
        source="anaf_company", status="ok", facts=[fact("anaf_company", key, value) for key, value in values.items()]
    )


def financials(years: dict[int, dict[str, int]], **options) -> SourceResult:
    facts = [
        fact("anaf_financials", key, value, year, date(year, 12, 31))
        for year, values in years.items()
        for key, value in values.items()
    ]
    return SourceResult(source="anaf_financials", status="ok" if facts else "not_found", facts=facts, **options)


def with_older(result: SourceResult, imported: tuple[int, ...] = (), asked: tuple[int, ...] = ()) -> SourceResult:
    """With older balance sheets: those of `imported` from the files of data.gov.ro, those of `asked` from ANAF."""
    facts = [
        f.model_copy(
            update={
                "source_url": f"https://data.gov.ro/dataset/bilant_{f.as_of.year}",
                "retrieved_at": datetime(2026, 11, 5, 10, tzinfo=UTC),
            }
        )
        for f in financials(dict.fromkeys(imported, HEALTHY_YEAR)).facts
    ]
    facts += financials(dict.fromkeys(asked, HEALTHY_YEAR)).facts
    return result.model_copy(update={"older": Older(facts=facts, since=2008)})


def registry(*statuses: tuple[int, str]) -> SourceResult:
    facts = []
    for number, (code, name) in enumerate(statuses, 1):
        facts.append(fact("registry", "status_code", code, number, date(2026, 12, 3)))
        facts.append(fact("registry", "status", name, number, date(2026, 12, 3)))
    return SourceResult(source="registry", status="ok", facts=facts)


def registry_of(file_date: date) -> SourceResult:
    """What the registry says of the company, from the file of this date."""
    return registry((1048, "funcțiune")).model_copy(update={"as_of": file_date, "representatives": represented()})


# More than 60 days before TODAY, and the last date that is not.
OLD, NOT_OLD = date(2026, 10, 23), date(2026, 10, 24)
OLD_NOTE = {
    "ro": "Datele registrului comerțului sunt mai vechi de 60 de zile, din 23.10.2026. Schimbările ulterioare lipsesc.",
    "en": "The trade registry data is more than 60 days old, of 23 October 2026. Later changes are missing.",
}


def vies(valid: bool = True) -> SourceResult:
    return SourceResult(source="vies", status="ok", facts=[fact("vies", "valid", valid)])


BUYER = "COMUNA EXEMPLU"


def award(kind: str = "contract", **values) -> Award:
    values = {"buyer": BUYER, "signed": date(2026, 2, 3), "value": 1_234_567, "url": None} | values
    return Award(kind=kind, **values)


def eu_award(number: int = 1, **values) -> Award:
    url = f"https://ted.europa.eu/en/notice/-/detail/{number}-2026"
    return award("notice", **{"value": None, "url": url} | values)


def _awards(source: str, partial: bool, values: dict) -> SourceResult:
    counts = {"contracts": 0, "frameworks": 0, "call_offs": 0, "buyers": 0, "newest": []}
    awards = Awards(**counts | values)
    return SourceResult(
        source=source,
        status="ok" if awards.total else "not_found",
        facts=[],
        partial=partial,
        url="https://source.example/page",
        retrieved_at=datetime(2026, 12, 23, 10, tzinfo=UTC),
        as_of=TODAY,
        awards=awards,
    )


def contracts(missing: tuple[str, ...] = (), **values) -> SourceResult:
    """The public contracts, none unless `values` say otherwise."""
    covered = {"since": "2024-Q4", "until": "2026-Q3", "missing": list(missing)}
    return _awards("contracts", bool(missing), covered | values)


def tenders(partial: bool = False, **values) -> SourceResult:
    return _awards("tenders", partial, {"since": ""} | values)


def project(**values) -> Project:
    values = {
        "title": "Proiect de test",
        "programme": "POR",
        "value": 2_345_678,
        "stage": "finished",
        "started": date(2019, 2, 3),
    } | values
    return Project(**values)


CUT_OFF, EARLIER_CUT_OFF = date(2025, 8, 31), date(2024, 9, 16)


def eu_funds(*newest: Project, **values) -> SourceResult:
    """The EU-funded projects, only these unless `values` say otherwise."""
    dates = dict.fromkeys(("POIM", "POR", "POCU", "POC"), CUT_OFF) | {"POCA": EARLIER_CUT_OFF, "POAT": CUT_OFF}
    values = {"total": len(newest), "programmes": dates | {"POAD": EARLIER_CUT_OFF}} | values
    projects = Projects(newest=list(newest), **values)
    return SourceResult(
        source="eu_funds",
        status="ok" if projects.total else "not_found",
        facts=[],
        partial=bool(projects.missing or projects.unclear or projects.unlisted),
        url="https://source.example/page",
        retrieved_at=datetime(2026, 12, 23, 10, tzinfo=UTC),
        projects=projects,
    )


LIST_DATE = date(2026, 12, 8)


def sanctions(matches: int = 0, partial: bool = False) -> SourceResult:
    """The first three of the organisations with the name are given. The list was compared long ago if `partial`."""
    checked = datetime(2026, 12, 12 if partial else 22, 23, 30, tzinfo=UTC)
    facts = [fact("sanctions", "matches", matches, as_of=LIST_DATE)]
    facts += [
        fact("sanctions", "reference", f"EU.{number}.99", number, LIST_DATE) for number in range(1, min(matches, 3) + 1)
    ]
    facts = [found.model_copy(update={"retrieved_at": checked}) for found in facts]
    return SourceResult(
        source="sanctions", status="ok", facts=facts, partial=partial, retrieved_at=checked, as_of=LIST_DATE
    )


def won(**values) -> SourceResult:
    """Fourteen contracts of three kinds."""
    newest = [award("call_off", value=None), award("framework", signed=date(2026, 1, 9)), award(value=5)]
    counts = {"contracts": 5, "frameworks": 2, "call_offs": 7, "buyers": 4, "newest": newest}
    return contracts(**counts | values)


def overview(total: int = 0, **values) -> CourtOverview:
    """An overview whose cases are all unclear, unless `values` say otherwise."""
    values = {
        "total": total,
        "started": 0,
        "against": 0,
        "own_insolvency": 0,
        "creditor": 0,
        "criminal": 0,
        "other": total,
        "categories": [CategoryCount("Civil", total)] if total else [],
        "suing": [],
        "suing_more": 0,
        "suing_left_out": 0,
        "suing_unnamed": 0,
        "creditors": [],
        "creditors_more": 0,
        "creditors_left_out": 0,
        "creditors_unnamed": 0,
    } | values
    return CourtOverview(**values)


# Invented names, which must never reach Claude, a log or a watch's baseline.
SUING = "PARTEA SRL"
SUING_PERSON = "EXEMPLU VASILE"
CREDITOR = "CREDITOAREA SRL"
PERSON = "PERSOANA UNU"


def detailed_courts(**values) -> SourceResult:
    """Seven cases, some of them against the company, one its own insolvency."""
    seen = {
        "started": 1,
        "against": 3,
        "creditor": 1,
        "criminal": 1,
        "other": 0,
        "own_insolvency": 1,
        "categories": [CategoryCount("Litigii cu profesioniştii", 4), CategoryCount("Civil", 3)],
        "suing": [CourtParty(SUING, 2, date(2026, 2, 3)), CourtParty(SUING_PERSON, 1, None)],
        "creditors": [CourtParty(CREDITOR, 1, date(2026, 2, 3))],
    } | values
    cases = [creditor_case() | {"number": f"{n}/3/2025"} for n in range(7)]
    return courts(*cases).model_copy(update={"overview": overview(7, **seen)})


def represented(status: str = "ok", **values) -> Representatives:
    people = [Representative(PERSON, "administrator"), Representative("PERSOANA DOI", "lichidator judiciar")]
    values = {"file_date": date(2026, 12, 3), "people": people, "more": 0} | values
    return Representatives(status=status, **values)


def courts(*cases: dict[str, str], unclear: int = 0, unclear_insolvencies: int = 0, partial: bool = False):
    """Each case is given by its keys without `case_`. As from the source, only the first 20 are listed."""
    facts = [
        fact("courts", "case_count", len(cases)),
        fact("courts", "own_insolvency_count", sum(case.get("insolvency") == "own" for case in cases)),
        fact("courts", "unclear_match_count", unclear),
        fact("courts", "unclear_insolvency_count", unclear_insolvencies),
        fact("courts", "searched_from", "2023-12-23"),
    ]
    for number, case in enumerate(cases[:20], 1):
        facts += [fact("courts", f"case_{key}", value, number) for key, value in case.items() if value != ""]
    keys = [
        CaseKey(
            case["number"],
            case["court"],
            case.get("insolvency") == "own",
            date.fromisoformat(case["date"]) if case.get("date") else None,
        )
        for case in cases
    ]
    seen = overview(len(cases))
    return SourceResult(source="courts", status="ok", facts=facts, partial=partial, case_keys=keys, overview=seen)


def own_case(day: str, number: str = "1234/3/2025") -> dict[str, str]:
    return {
        "number": number,
        "court": "TribunalulBUCURESTI",
        "date": day,
        "category": "Faliment",
        "role": "Debitor",
        "insolvency": "own",
    }


def creditor_case(day: str = "2025-05-05") -> dict[str, str]:
    return {
        "number": "77/3/2025",
        "court": "TribunalulCLUJ",
        "date": day,
        "category": "Faliment",
        "role": "Creditor",
        "insolvency": "other",
    }


HEALTHY_YEAR = {
    "net_revenue": 1_000_000,
    "net_profit": 50_000,
    "net_loss": 0,
    "total_equity": 300_000,
    "total_debt": 90_000,
    "employees": 12,
}


# What a balance sheet has beside the figures above.
MORE_FIGURES = {
    "total_income": 1_100_000,
    "total_expenses": 1_040_000,
    "fixed_assets": 150_000,
    "current_assets": 240_000,
    "inventories": 60_000,
    "receivables": 80_000,
    "cash": 101_500,
}


def healthy() -> list[SourceResult]:
    return [
        company(),
        financials({2025: HEALTHY_YEAR, 2024: HEALTHY_YEAR}),
        courts(),
        registry((1048, "funcțiune")),
        vies(),
        contracts(),
        tenders(),
        eu_funds(),
        sanctions(),
    ]


def all_facts(results: list[SourceResult]) -> list[Fact]:
    return [fact for result in results for fact in result.facts]
