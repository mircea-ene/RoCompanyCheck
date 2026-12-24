"""Typed facts that the data sources produce."""

from datetime import date, datetime
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict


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
]


class Flag(_Frozen):
    code: FlagCode
    severity: Literal["info", "warning", "serious"]
    # The facts that show it. A missing balance sheet may have none.
    fact_ids: list[str]


class Sentence(_Frozen):
    text: str
    fact_ids: list[str]


class Report(_Frozen):
    company: Company
    results: list[SourceResult]
    flags: list[Flag]
    # The whole summary, in the language the report was asked for.
    sentences: list[Sentence]
    created_at: datetime
    # Claude was asked for sentences and did not answer usably.
    summary_failed: bool = False


class Refusal(_Frozen):
    """Why there is no report."""

    reason: Literal["not_found", "not_legal_entity", "unavailable", "daily_limit"]
