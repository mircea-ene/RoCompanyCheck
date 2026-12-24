import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime

import pytest

from company_check import find
from company_check.cui import InvalidCui, parse_cui
from company_check.names import search_name

DAY = date(2026, 12, 3)


def is_cui(number: int) -> bool:
    try:
        return parse_cui(str(number)) == number
    except InvalidCui:
        return False


CUIS = [number for number in range(1000, 2000) if is_cui(number)]


async def add(pool, *names, struck_off=False) -> list[int]:
    """Add companies with these names, and return their CUIs."""
    if not await pool.fetchval("SELECT count(*) FROM onrc_import"):
        await pool.execute("INSERT INTO onrc_import VALUES ($1, 'https://data.gov.ro/x', now())", DAY)
    first = await pool.fetchval("SELECT count(*) FROM onrc_company")
    added = CUIS[first : first + len(names)]
    for cui, name in zip(added, names, strict=True):
        await pool.execute(
            "INSERT INTO onrc_name (cui, name, search, struck_off) VALUES ($1, $2, $3, $4)",
            cui,
            name,
            f" {search_name(name)} ",
            struck_off,
        )
        await pool.execute(
            "INSERT INTO onrc_company VALUES ($1, $2, $3)", cui, f"J40/{cui}/2000", 1084 if struck_off else 1048
        )
    return added


async def found_names(pool, text) -> list[str]:
    return [match.name for match in (await find.find_companies(pool, text)).matches]


async def test_the_order_of_the_matches(pool):
    # Each group: struck off first here, to show that it is moved behind.
    await add(pool, "ZARVON SRL", "ZARVON IMPEX SRL", "GRUP ZARVON SRL", "ZARVAN SRL", struck_off=True)
    await add(pool, "ZARVEN SRL", "NOUL ZARVON SRL", "ZARVONEX SRL", "S.C. Zarvon S.A.", "FARA LEGATURA SRL")

    found = await find.find_companies(pool, "zarvon")

    assert [(match.name, match.same, match.struck_off) for match in found.matches] == [
        ("S.C. Zarvon S.A.", True, False),
        ("ZARVON SRL", True, True),
        ("ZARVONEX SRL", False, False),
        ("ZARVON IMPEX SRL", False, True),
        ("NOUL ZARVON SRL", False, False),
        ("GRUP ZARVON SRL", False, True),
        ("ZARVEN SRL", False, False),
        ("ZARVAN SRL", False, True),
    ]
    assert (found.file_date, found.more) == (DAY, False)


async def test_all_the_words_in_any_order(pool):
    await add(pool, "GAMMA NORD ZARVON SRL", "GAMMA SUD SRL", "NORDIC GAMMAX SRL")

    assert await found_names(pool, "zarvon gamma") == ["GAMMA NORD ZARVON SRL"]


@pytest.mark.parametrize("text", ["ZARVONA TRANS", "ZARVO TRANS", "ZRAVON TRANS", "ZARVON TRNAS", "ZARVONTRANS"])
async def test_a_typing_error(pool, text):
    await add(pool, "ZARVON TRANS SRL", "MOBILA DE LEMN SRL")

    found = await find.find_companies(pool, text)

    assert [(match.name, match.same) for match in found.matches] == [("ZARVON TRANS SRL", False)]


async def test_names_that_only_share_letters_are_not_listed(pool):
    # Enough of them to push out the right one, which is struck off and so comes last.
    await add(pool, *(f"ZARVON {word}" for word in ("TRUST", "TREND", "TRUCK", "TRADE", "TRACT", "TRAIN") * 2))
    await add(pool, "ZARVON TRANS SRL", struck_off=True)

    assert await found_names(pool, "zarvon trnas") == ["ZARVON TRANS SRL"]


async def test_a_long_name_with_a_word_too_many(pool):
    await add(pool, "ZARVON CONSTRUCT INVEST SRL")

    assert await found_names(pool, "zarvon construct invest sud") == ["ZARVON CONSTRUCT INVEST SRL"]


@pytest.mark.parametrize(
    ("a", "b", "most", "errors"),
    [
        ("ZARVON", "ZARVON", 1, 0),
        ("ZARVON", "ZARVN", 1, 1),
        ("ZARVON", "ZARVOON", 1, 1),
        ("ZARVON", "ZARVEN", 1, 1),
        ("ZARVON", "ZRAVON", 1, 1),
        ("ZARVON", "ARVNO", 1, None),
        ("ZARVON", "ARVNO", 2, 2),
        ("ZARVON", "ZARVONEXT", 2, None),
        ("ZARVON", "", 2, None),
    ],
)
def test_typing_errors(a, b, most, errors):
    assert find._typing_errors(a, b, most) == find._typing_errors(b, a, most) == errors


@pytest.mark.parametrize(
    ("text", "name", "same"),
    [
        ("zarvon", "ZARVON SRL", True),
        ("zarvon srl", "S.C. ZARVON S.R.L.", True),
        ("zarvon sa", "ZARVON SRL", False),
        ("zarvon srl", "ZARVON SRL-D", False),
        ("zarvon sa", "ZARVON", False),
    ],
)
async def test_a_legal_form_that_was_typed_must_be_the_same(pool, text, name, same):
    await add(pool, name)

    (match,) = (await find.find_companies(pool, text)).matches

    assert (match.name, match.same) == (name, same)


async def test_a_company_with_several_names_and_registrations_is_listed_once(pool):
    (cui,) = await add(pool, "ZARVON SRL")
    await pool.execute(
        "INSERT INTO onrc_name (cui, name, search, struck_off) VALUES ($1, 'ZARVON IMPEX', ' ZARVON IMPEX ', false)",
        cui,
    )
    await pool.execute("INSERT INTO onrc_company VALUES ($1, 'J99/1/2020', 1084), ($1, 'J12/1/2010', 1048)", cui)
    await pool.execute("DELETE FROM onrc_company WHERE reg_no LIKE 'J40/%'")

    (match,) = (await find.find_companies(pool, "zarvon")).matches

    # The registration that is not struck off.
    assert match == find.Match(cui, "ZARVON SRL", "J12/1/2010", struck_off=False, same=True)


@pytest.mark.parametrize("prefix", ["ZARVON {}", "{} ZARVON", "ZARVON"], ids=["starts", "contains", "same"])
async def test_more_than_ten(pool, prefix):
    names = [prefix.format(f"{chr(65 + i) * 6} SRL") for i in range(11)]
    await add(pool, *names[:10])
    ten = await find.find_companies(pool, "zarvon")
    await add(pool, names[10])
    eleven = await find.find_companies(pool, "zarvon")

    assert (len(ten.matches), ten.more) == (10, False)
    assert (len(eleven.matches), eleven.more) == (10, True)


@pytest.mark.parametrize("text", ["%%%", "___", "%", "ab", "SC AB SRL", "SRL", "", "\x00", "a" * 201, "🙂🙂🙂"])
async def test_too_short_or_too_long(text):
    with pytest.raises(find.InvalidName):
        await find.find_companies(None, text)


@pytest.mark.parametrize(
    "text", ["zar%von", "zar_von", "%zarvon%'; DROP TABLE onrc_name; --", "zar\\von", "zarvon\x00", "' OR 1=1 --"]
)
async def test_special_characters_match_nothing_by_themselves(pool, text):
    await add(pool, "MOBILA DE LEMN SRL")

    assert await found_names(pool, text) == []
    assert await pool.fetchval("SELECT count(*) FROM onrc_name") == 1


async def test_no_match_still_has_the_file_date(pool):
    await add(pool, "MOBILA DE LEMN SRL")

    assert await find.find_companies(pool, "zarvon") == find.Found(DAY, [], False)


async def test_without_names_the_registry_is_not_imported(pool):
    assert await find.find_companies(pool, "zarvon") is None
    await pool.execute(
        "INSERT INTO onrc_import VALUES ($1, 'https://data.gov.ro/x', $2)", DAY, datetime.now().astimezone()
    )
    # As after an import from before names were kept.
    assert await find.find_companies(pool, "zarvon") is None


class HeldPool:
    """Gives the same connection each time, without the reset that a pool makes when it gets one back."""

    def __init__(self, connection):
        self.connection = connection

    @asynccontextmanager
    async def acquire(self, **options):
        yield self.connection


async def test_a_search_has_a_time_limit_for_itself_only(pool, monkeypatch):
    await add(pool, "ZARVON SRL")
    settings = ("statement_timeout", "plan_cache_mode", "pg_trgm.similarity_threshold")
    async with pool.acquire() as connection:
        held = HeldPool(connection)
        # Loads the extension's library, without which its setting is unknown.
        await connection.execute("SELECT 'a' % 'b'")
        before = [await connection.fetchval(f"SHOW {name}") for name in settings]

        assert await found_names(held, "zarvon") == ["ZARVON SRL"]
        assert [await connection.fetchval(f"SHOW {name}") for name in settings] == before

        monkeypatch.setattr(find, "_STATEMENT_MS", 50)
        async with pool.acquire() as blocker, blocker.transaction():
            await blocker.execute("LOCK TABLE onrc_name")
            with pytest.raises(find.asyncpg.QueryCanceledError):
                await asyncio.wait_for(find.find_companies(held, "zarvon"), 5)

        assert [await connection.fetchval(f"SHOW {name}") for name in settings] == before
