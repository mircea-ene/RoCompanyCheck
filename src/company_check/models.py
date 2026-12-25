"""Typed facts that the data sources produce."""

from datetime import date, datetime
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict

# The sources that watches follow, and all that a report has, in its order. A stored report can lack any that watches do
# not follow.
WATCHED_SOURCES = ("anaf_company", "anaf_financials", "courts", "registry")
SOURCES = (*WATCHED_SOURCES, "vies", "contracts", "tenders", "eu_funds", "sanctions")
# Those whose partial result does not shorten the reuse of a report: they are read from an import, so what is missing
# stays so until the next one, and a new check cannot fill it. Not the registry, whose partial result does shorten it.
IMPORTED_SOURCES = ("contracts", "eu_funds", "sanctions")
# Those that can raise a flag. Without one of them, "no flags" says less.
FLAG_SOURCES = (*WATCHED_SOURCES, "sanctions")


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class Fact(_Frozen):
    id: str
    key: str
    value: str | int | bool | None
    source: str
    source_url: str
    retrieved_at: datetime
    as_of: date | None


class CaseKey(NamedTuple):
    """One court case, only as far as watches need it to compare two answers."""

    number: str
    court: str
    # The company is the debtor in an insolvency.
    own: bool
    # None: the source gives no date.
    filed: date | None


class CategoryCount(NamedTuple):
    # As the court writes it.
    name: str
    cases: int


class CourtParty(NamedTuple):
    """A company, an institution or a person. The name is for the user only, never for Claude.

    Parties are told apart by their names alone, so two people with one name count as one party.
    """

    # As the court writes it.
    name: str
    cases: int
    latest: date | None


class CourtOverview(_Frozen):
    """All the cases that the fact `case_count` counts, each in one of the groups below."""

    total: int
    started: int
    against: int
    # Insolvencies with the company as the debtor.
    own_insolvency: int
    # Insolvencies of others with the company as a creditor.
    creditor: int
    criminal: int
    # Neither, or not clear from the company's roles.
    other: int
    # The same cases by category, the most first.
    categories: list[CategoryCount]
    # Who claims something in the cases against the company and in its own insolvencies: those with the most cases
    # first, and how many more there are.
    suing: list[CourtParty]
    suing_more: int
    # How many parties are left out because the name may be the company's own.
    suing_left_out: int = 0
    # How many of those cases name nobody who claims something, nor a creditor.
    suing_unnamed: int = 0
    # The same for the creditors in the company's own insolvencies, as the court lists them. One that also claims
    # something is in both lists. None in what was stored before this field.
    creditors: list[CourtParty] | None = None
    creditors_more: int = 0
    creditors_left_out: int = 0
    creditors_unnamed: int = 0


class Representative(NamedTuple):
    """A legal representative. The name is for the user only, never for Claude."""

    name: str
    # As the registry writes it, such as "administrator" or "lichidator judiciar".
    role: str


class Representatives(_Frozen):
    # "ok": all that the file has, perhaps none. "partial": there may be others, because one of the company's
    # registration numbers stands for several companies. "unavailable": nothing can be told, because all of them do or
    # the company is not in the file. "failed": the lookup failed. "not_imported": the file never was.
    status: Literal["ok", "partial", "unavailable", "failed", "not_imported"]
    file_date: date | None = None
    # The first few, administrators before others, and how many more there are.
    people: list[Representative] = []
    more: int = 0


class Award(NamedTuple):
    """A public contract that the company won, or a notice of awarded contracts."""

    # As the source writes it. Empty: it does not say.
    buyer: str
    # Of a notice, the day it was published.
    signed: date | None
    # For the whole contract, also when several companies share it. Never to be added up: the same value is repeated
    # across lots, partners, framework agreements and the contracts under them. In lei. A notice has none.
    value: int | None
    # "contract", "framework", "call_off" for a contract under a framework agreement, or "notice".
    kind: str
    url: str | None


class Awards(_Frozen):
    """What a source has of the public contracts that the company won."""

    # Those that are neither of the next two. Of TED, the notices.
    contracts: int
    frameworks: int
    call_offs: int
    # Different ones: by their number, or by their name in TED, where one can have several names.
    buyers: int
    # The first few, by date.
    newest: list[Award]
    # The first and the last quarter covered, such as 2024-Q4, and those that are missing or incomplete, which can be
    # after the last one. Empty for TED, which is not published by quarter.
    since: str
    until: str = ""
    missing: list[str] = []
    # There are more than were counted.
    more: bool = False
    # TED only: notices that may name the company, but not certainly. They are not counted above.
    unmatched: int = 0

    @property
    def total(self) -> int:
        """How many there are. A number of contracts: their values have no total."""
        return self.contracts + self.frameworks + self.call_offs


class Project(NamedTuple):
    """An EU-funded project of the company."""

    # As the source writes it.
    title: str = ""
    # Such as "POR".
    programme: str = ""
    # The total value of the whole project, in lei. None: the source does not give it.
    value: int | None = None
    # "finished", "running", "unfinished", "phased", "terminated", "terminating", "nonfunctional" or "unknown".
    stage: str = "unknown"
    started: date | None = None


class Projects(_Frozen):
    """What the lists of EU-funded projects have under the company's name."""

    # Those that are certainly the company's.
    total: int = 0
    # The first few, by the day they started.
    newest: list[Project] = []
    # The programmes that were checked, and the date that the publisher gives the list of each.
    programmes: dict[str, date] = {}
    # Those whose list could not be read.
    missing: list[str] = []
    # How many more can be another company's: it has the name too, or the list gives another legal form.
    unclear: int = 0
    # The registry does not have the company under this name, so its projects would not have been kept.
    unlisted: bool = False


class Older(_Frozen):
    # The balance sheets from before the years in `facts`. For the user, not for rules, watches or Claude.
    facts: list[Fact]
    # The first year looked at, and the years that could not be checked.
    since: int
    missing: list[int] = []


class Measure(NamedTuple):
    """A figure of a company and the quartiles of its industry. In thousandths, but revenue per employee in lei."""

    value: int
    # None: there is no comparison.
    low: int | None = None
    middle: int | None = None
    high: int | None = None
    # How many digits of the code the companies compared with share, and how many they are. Each measure has its own,
    # because one that fewer companies have can be compared with a wider group. None and 0: too few with two digits too.
    level: int | None = None
    companies: int = 0


class Industry(_Frozen):
    """How a company compares with those of the same activity, in one year."""

    year: int
    # The company's CAEN code, four digits, and its name, None if it is not known.
    caen: str
    name: str | None = None
    # None: the company has no value.
    margin: Measure | None = None
    growth: Measure | None = None
    debt_ratio: Measure | None = None
    revenue_per_employee: Measure | None = None


class Comparison(_Frozen):
    """How the lookup of the company's industry ended. For the user only."""

    # not_listed: the imported balance sheets give no code of activity for the company.
    status: Literal["ok", "not_imported", "not_listed", "failed"]
    # Only with "ok".
    industry: Industry | None = None


class SourceResult(_Frozen):
    source: str
    status: Literal["ok", "not_found", "failed"]
    facts: list[Fact]
    # Some data could not be fetched, or the list is cut short.
    partial: bool = False
    # Where and when the source was checked, and the date of its data, also for a result without facts.
    url: str | None = None
    retrieved_at: datetime | None = None
    as_of: date | None = None
    # Courts only: every case found, also those beyond the listed ones. Data for comparison, never to be shown.
    # None in what was stored before this field.
    case_keys: list[CaseKey] | None = None
    # Courts only. For the user, not for rules, summary or watches. None in what was stored before this field.
    overview: CourtOverview | None = None
    # Registry only, likewise.
    representatives: Representatives | None = None
    # Public contracts and EU tenders only, unless the check failed. For the user, not for rules, summary or watches.
    awards: Awards | None = None
    # EU-funded projects only, likewise.
    projects: Projects | None = None
    # Balance sheets only. None in what was stored before this field.
    older: Older | None = None


class Company(_Frozen):
    cui: int
    name: str
    reg_no: str
    is_legal_entity: bool


FlagCode = Literal[
    "inactive_anaf",
    "deregistered",
    "not_vat_payer",
    "insolvency_status",
    "dissolution_status",
    "insolvency_case",
    "similar_name_insolvency",
    "negative_equity",
    "net_loss",
    "revenue_drop",
    "no_recent_balance_sheet",
    "sanctions_name_match",
]


class Flag(_Frozen):
    code: FlagCode
    severity: Literal["info", "warning", "serious"]
    # The facts that show it. A missing balance sheet may have none.
    fact_ids: list[str]


class Sentence(_Frozen):
    text: str
    fact_ids: list[str]


class Reason(_Frozen):
    """One thing behind a risk level: a sign, a state of the company, a note, or why there is no level."""

    code: Literal[
        # Signs.
        "no_balance_sheet",
        "revenue_drop",
        "net_loss",
        "debt_ratio",
        "low_cash",
        "receivables",
        "large_debt",
        # States, named as their flags.
        "inactive_anaf",
        "deregistered",
        "insolvency_status",
        "dissolution_status",
        "insolvency_case",
        # Notes.
        "small_debt",
        "state_unchecked",
        # Why there is no level.
        "failed",
        "partial",
        "none",
        "new",
        "old",
    ]
    year: int | None = None
    # In lei, in the order that the text of the code names them.
    amounts: list[int] = []


class Risk(_Frozen):
    """How likely the company is to become insolvent. For the user, not for watches or Claude."""

    level: Literal["low", "medium", "high", "state", "unknown"]
    # Never shown.
    points: int
    reasons: list[Reason]
    # The year of the balance sheet that the level is based on. None: the level is not from figures.
    year: int | None = None


class Report(_Frozen):
    company: Company
    results: list[SourceResult]
    flags: list[Flag]
    # The whole summary, in the language the report was asked for.
    sentences: list[Sentence]
    created_at: datetime
    # Claude was asked for sentences and did not answer usably.
    summary_failed: bool = False
    # The sources still being checked. Only in the preliminary report, which is never stored and which only the "brief"
    # of views can show.
    pending: list[str] = []
    # None: the report is preliminary, or from before the risk level.
    risk: Risk | None = None
    # None: the report is from before the comparison with the industry.
    comparison: Comparison | None = None

    def result(self, source: str) -> SourceResult | None:
        """What this source gave. None: the report is from before the source was added."""
        return next((result for result in self.results if result.source == source), None)


class Refusal(_Frozen):
    """Why there is no report."""

    reason: Literal["not_found", "not_legal_entity", "unavailable", "daily_limit"]
