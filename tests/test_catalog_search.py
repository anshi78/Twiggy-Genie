"""Search must say what it withheld, and must not cry wolf.

These run against the **real supplied catalogue** loaded into an in-memory
database, not fixtures, because the behaviour being tested is a property of
that data: which dishes are named what, and which of them a given profile
cannot eat. A hand-written fixture would pass while the product failed.

The two failure modes under test are opposites, and both were observed:

1. **Silent substitution.** A shellfish-allergic user asks for prawn curry and
   gets fish, with no mention of why. The guardrail held -- nothing unsafe was
   added -- and the user was still misled.
2. **Crying wolf.** A vegetarian asks for dosa at a restaurant called Dosa
   Junction and is told the chicken rolls are unavailable. True, irrelevant,
   and the fastest way to teach someone to ignore warnings.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base
from app.policy import Profile
from app.seed import seed_catalogue
from app.services.catalog import _query_terms, cuisine_served_in, search_restaurants


#: Seeding 120 restaurants and 3,000 dishes takes long enough that doing it per
#: test would be noticeable, and an in-memory database cannot outlive the event
#: loop of the test that created it. So it is built once into a temp file, by a
#: loop of its own, and each test opens its own engine against that file.
_DB_PATH = Path(tempfile.gettempdir()) / "twiggy_catalog_test.sqlite3"


async def _build(path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        await seed_catalogue(session)
        await session.commit()
    await engine.dispose()


if _DB_PATH.exists():
    _DB_PATH.unlink()
asyncio.run(_build(_DB_PATH))


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine(f"sqlite+aiosqlite:///{_DB_PATH.as_posix()}")
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        yield s
    await engine.dispose()


def veg(city="Delhi"):
    return Profile(diet="veg", allergens=frozenset(), city=city)


def shellfish_allergic(city="Mumbai"):
    return Profile(diet="nonveg", allergens=frozenset({"shellfish"}), city=city)


# --------------------------------------------------------------------------
# Query term expansion
# --------------------------------------------------------------------------


def test_phrase_is_tried_before_its_words():
    assert _query_terms("chicken biryani")[0] == "chicken biryani"


def test_short_words_are_dropped():
    """"for", "and" and "two" match half the menu."""
    assert _query_terms("biryani for two") == ["biryani for two", "biryani"]


def test_empty_query_expands_to_nothing():
    assert _query_terms("") == []
    assert _query_terms("   ") == []


# --------------------------------------------------------------------------
# Blocked matches are reported
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_allergen_match_is_reported_not_hidden(session):
    result = await search_restaurants(
        session, profile=shellfish_allergic(), query="prawn curry", limit=3
    )
    assert result.blocked, "prawn curry exists; the user must be told why they cannot have it"
    assert all("shellfish" in b.reason for b in result.blocked)
    assert "shellfish" in result.note


@pytest.mark.asyncio
async def test_blocked_is_reported_even_when_safe_results_exist(session):
    """The case that actually bit us.

    The agent searched "fried rice" rather than "egg fried rice", found
    something safe, and served it without ever mentioning the egg. Reporting
    blocked matches only when the result set is empty misses exactly this.
    """
    result = await search_restaurants(session, profile=veg(), query="fried rice", limit=3)
    assert result.hits, "there are safe fried rice dishes"
    assert result.blocked, "egg fried rice was filtered out and must be named"
    assert any("Egg" in b.name for b in result.blocked)


@pytest.mark.asyncio
async def test_a_word_of_the_phrase_rescues_an_unnamed_dish(session):
    """No menu lists "chicken biryani", but "chicken" is the real objection."""
    result = await search_restaurants(session, profile=veg(), query="chicken biryani", limit=3)
    assert result.blocked
    assert all(b.reason == "not veg" for b in result.blocked)
    assert all("hicken" in b.name or "Chicken" in b.name for b in result.blocked)


@pytest.mark.asyncio
async def test_reason_is_phrased_for_the_user(session):
    result = await search_restaurants(
        session, profile=shellfish_allergic(), query="prawn", limit=2
    )
    assert result.blocked[0].reason == "contains shellfish, which you avoid"


# --------------------------------------------------------------------------
# ... and only when they are relevant
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restaurant_name_match_does_not_manufacture_warnings(session):
    """Dish search also matches restaurant and cuisine.

    A vegetarian asking for "dosa" matches Dosa Junction, whose menu includes
    chicken. Those dishes are not what was asked for, so naming them is noise.
    """
    result = await search_restaurants(session, profile=veg(), query="dosa", limit=3)
    assert result.hits
    assert result.blocked == []


@pytest.mark.asyncio
async def test_nothing_blocked_when_the_user_can_eat_everything(session):
    result = await search_restaurants(
        session,
        profile=Profile(diet="nonveg", allergens=frozenset(), city="Delhi"),
        query="biryani",
        limit=3,
    )
    assert result.blocked == []


@pytest.mark.asyncio
async def test_unknown_word_is_treated_as_a_hint_not_a_name(session):
    result = await search_restaurants(session, profile=veg(), query="pizza", limit=3)
    assert result.blocked == []
    assert "treated as a hint" in result.note


@pytest.mark.asyncio
async def test_search_still_iterates_like_a_list(session):
    """Callers that only want the hits should not have to care."""
    result = await search_restaurants(session, profile=veg(), limit=3)
    assert len(result) == len(result.hits)
    assert [h for h in result] == result.hits


@pytest.mark.asyncio
async def test_a_cuisine_the_city_lacks_is_flagged(session):
    """The supplied catalogue has no Chinese restaurant in Hyderabad.

    This is the gap behind eval intent 10 ("chinese food, I am allergic to
    soy"): the agent dropped the cuisine, served a biryani, and said nothing.
    The search has to be able to tell "we do not cover this here" apart from
    "your filters were too tight", or the agent cannot say which happened.
    """
    result = await search_restaurants(
        session,
        profile=Profile(diet="veg", allergens=frozenset(["soy"]), city="Hyderabad"),
        cuisine="Chinese",
        limit=3,
    )
    assert result.cuisine_unavailable == "Chinese"
    assert result.hits == []


@pytest.mark.asyncio
async def test_a_cuisine_the_city_has_is_not_flagged(session):
    result = await search_restaurants(
        session,
        profile=Profile(diet="nonveg", allergens=frozenset(), city="Hyderabad"),
        cuisine="Biryani",
        limit=3,
    )
    assert result.cuisine_unavailable == ""
    assert result.hits


@pytest.mark.asyncio
async def test_cuisine_availability_ignores_the_profile(session):
    """A vegan-unfriendly seafood menu is still seafood coverage.

    If this used the filtered result it would report "no seafood here" to a
    vegetarian, which is false and would have the agent say so out loud.
    """
    assert await cuisine_served_in(session, "Seafood", "Hyderabad") is True
    assert await cuisine_served_in(session, "Chinese", "Hyderabad") is False


@pytest.mark.asyncio
async def test_describe_state_reads_an_empty_cart(session):
    """The fallback for a model that returns nothing must not itself fail.

    It touches the ORM, so it belongs in a test with a database behind it --
    an earlier version named a column that does not exist and would have
    raised inside the streaming turn, turning a silent reply into a crash.
    """
    from app.agent.genie import describe_state
    from app.models import User

    user = User(
        email="silent@example.com",
        password_hash="x",
        diet="veg",
        allergens=[],
        city="Delhi",
        default_budget=500,
    )
    session.add(user)
    await session.flush()

    said = await describe_state(session, user)
    assert "cart is still empty" in said


@pytest.mark.asyncio
async def test_a_restaurant_named_for_a_cuisine_is_not_that_cuisine(session):
    """Delhi's "Biryani Express 93" sells pani puri and kathi rolls.

    A dish-name fallback used to match it and offer that as the biryani the
    user asked for. The catalogue now reports the gap honestly instead.
    """
    result = await search_restaurants(
        session,
        profile=Profile(diet="nonveg", allergens=frozenset(), city="Delhi"),
        cuisine="Biryani",
        limit=6,
    )
    assert result.cuisine_unavailable == "Biryani"
    assert result.hits == []
