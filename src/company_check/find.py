"""Finding a company by its name, in the names imported from the trade registry.

The text searched for is not logged, here or by the callers.
"""

import asyncio
from collections.abc import Sequence
from datetime import date
from operator import itemgetter
from os.path import commonprefix
from typing import NamedTuple

import asyncpg

from company_check.names import legal_form, search_name
from company_check.sources.onrc import STRUCK_OFF

MAX_MATCHES = 10
_MIN_LETTERS = 3
# The longest names in the registry file.
_MAX_TEXT = 200
_STATEMENT_MS = 3000
_TOTAL_SECONDS = 8
# How much the letters of two names must have in common, from 0 to 1. Above the first the database gives them, which
# includes most names with typing errors and many others. Above the second they are similar even without looking closer.
_CANDIDATE = 0.3
_SIMILAR_ENOUGH = 0.7
_CANDIDATE_ROWS = 300
# From this many characters on, two typing errors are accepted and not only one.
_LONG_NAME = 8
# Rows, not companies: some companies are there under more than one name.
_ROWS = 100


class InvalidName(ValueError):
    """The text is too short or too long to search for."""


class Match(NamedTuple):
    cui: int
    # As the registry writes it.
    name: str
    reg_no: str
    struck_off: bool
    # The name searched for, however it is written. If a legal form was typed, the company has the same one.
    same: bool
    # The abbreviation of its county, or "" if it is not known.
    county: str = ""


class Found(NamedTuple):
    file_date: date
    matches: list[Match]
    # There are more matches than these.
    more: bool


# In these texts, `search` has a space before and after, so " WORD " is a whole word also at the ends.
# Struck-off companies come second in each. The two halves let the index give the rows already in order.
def _live_first(select: str, order: str) -> str:
    halves = (f"(SELECT * FROM ({select.format(struck_off=value)}) s ORDER BY {order})" for value in ("false", "true"))
    return " UNION ALL ".join(halves)


_COLUMNS = "SELECT cui, name, struck_off, search FROM onrc_name WHERE"
_SAME = _live_first(
    f"{_COLUMNS} struck_off = {{struck_off}} AND search = $1 ORDER BY cui, name LIMIT {_ROWS}", "cui, name"
)
_STARTS = _live_first(
    f"{_COLUMNS} struck_off = {{struck_off}} AND search >= $1 AND search < $2 AND search <> $3"
    f" ORDER BY search, cui, name LIMIT {_ROWS}",
    "search, cui, name",
)
_CANDIDATES = f"""
SELECT cui, name, struck_off, search, similarity(search, $1) AS similarity FROM onrc_name
WHERE search % $1 AND cui <> ALL($2::bigint[]) ORDER BY similarity DESC, search, cui, name LIMIT {_CANDIDATE_ROWS}
"""
# A company that moved has several registrations: the one that is not struck off is the current one.
_REGISTRATIONS = f"""
SELECT DISTINCT ON (cui) cui, reg_no, coalesce(max(county), '') AS county
FROM onrc_company WHERE cui = ANY($1::bigint[]) GROUP BY cui, reg_no
ORDER BY cui, {STRUCK_OFF}, reg_no DESC
"""


def _words_query(count: int) -> str:
    """The names with all of `count` words, given as the parameters after the first."""
    conditions = " AND ".join(f"search LIKE ${number}" for number in range(2, count + 2))
    return _live_first(
        f"{_COLUMNS} struck_off = {{struck_off}} AND cui <> ALL($1::bigint[]) AND {conditions}"
        f" ORDER BY search, cui, name LIMIT {_ROWS}",
        "search, cui, name",
    )


def _typing_errors(a: str, b: str, most: int) -> int | None:
    """How many characters were left out, added, changed or swapped with the next, or None if more than `most`."""

    def within(a: str, b: str, errors: int) -> bool:
        same = len(commonprefix((a, b)))
        a, b = a[same:], b[same:]
        if not a or not b:
            return len(a) + len(b) <= errors
        return errors > 0 and (
            within(a[1:], b[1:], errors - 1)
            or within(a[1:], b, errors - 1)
            or within(a, b[1:], errors - 1)
            or (a[:2] == b[1::-1] and within(a[2:], b[2:], errors - 1))
        )

    return next((errors for errors in range(most + 1) if within(a, b, errors)), None)


def _similar(rows: Sequence[asyncpg.Record], key: str) -> list[asyncpg.Record]:
    """The candidates that are really similar: those not struck off first, then those with the fewest typing errors."""
    most = 2 if len(key) >= _LONG_NAME else 1
    kept = []
    for row in rows:
        errors = _typing_errors(key, row["search"].strip(), most)
        if errors is not None or row["similarity"] >= _SIMILAR_ENOUGH:
            kept.append(((row["struck_off"], most + 1 if errors is None else errors, -row["similarity"]), row))
    return [row for _, row in sorted(kept, key=itemgetter(0))]


async def find_companies(pool: asyncpg.Pool, text: str) -> Found | None:
    """The companies with this name or a similar one, the best matches first. None: no names have been imported."""
    # Only letters, digits and single spaces are left, so nothing in it has a meaning in LIKE.
    key = search_name(text) if len(text) <= _MAX_TEXT else ""
    if len(key.replace(" ", "")) < _MIN_LETTERS:
        raise InvalidName
    async with asyncio.timeout(_TOTAL_SECONDS), pool.acquire() as connection, connection.transaction(readonly=True):
        # For this transaction only. The settings after the first are for plans that fit the text at hand.
        await connection.execute(
            f"""
            SET LOCAL statement_timeout = {_STATEMENT_MS};
            SET LOCAL plan_cache_mode = force_custom_plan;
            SET LOCAL jit = off;
            SET LOCAL pg_trgm.similarity_threshold = {_CANDIDATE};
            """
        )
        file_date = await connection.fetchval("SELECT file_date FROM onrc_import WHERE EXISTS (SELECT FROM onrc_name)")
        if file_date is None:
            return None
        found: dict[int, asyncpg.Record] = {}

        def add(rows: Sequence[asyncpg.Record]) -> bool:
            """Add the companies not found yet. Return whether that is more than are shown."""
            for row in rows:
                found.setdefault(row["cui"], row)
            return len(found) > MAX_MATCHES

        same, form = f" {key} ", legal_form(text)
        words = [f"% {word} %" for word in dict.fromkeys(key.split())]
        # Each search is slower than the one before, and needed only if those found too few.
        _ = (
            add(await connection.fetch(_SAME, same))
            # No character sorts after the last one of Unicode.
            or add(await connection.fetch(_STARTS, f" {key}", f" {key}\U0010ffff", same))
            or add(await connection.fetch(_words_query(len(words)), list(found), *words))
            or add(_similar(await connection.fetch(_CANDIDATES, same, list(found)), key))
        )
        shown = list(found.values())[:MAX_MATCHES]
        rows = await connection.fetch(_REGISTRATIONS, [row["cui"] for row in shown])
    registered = {row["cui"]: (row["reg_no"], row["county"]) for row in rows}
    matches = []
    for row in shown:
        reg_no, county = registered.get(row["cui"], ("", ""))
        is_same = row["search"] == same and form in (None, legal_form(row["name"]))
        matches.append(Match(row["cui"], row["name"], reg_no, row["struck_off"], is_same, county))
    return Found(file_date, matches, more=len(found) > MAX_MATCHES)
