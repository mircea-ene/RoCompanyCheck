"""Typed facts that the data sources produce."""

from datetime import date, datetime
from typing import Literal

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


class SourceResult(_Frozen):
    source: str
    status: Literal["ok", "not_found", "failed"]
    facts: list[Fact]
    # Some data could not be fetched, or the list is cut short.
    partial: bool = False


class Company(_Frozen):
    cui: int
    name: str
    reg_no: str
    is_legal_entity: bool
