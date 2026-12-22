"""Catalogue search and menus.

The important decision here is **safety-first filtering**: a user's diet and
allergens are applied as a default filter on search results, not merely checked
later at `add_to_cart`.

That is not redundant with the kernel. The two layers do different jobs:

  * Filtering here keeps unsafe dishes out of the model's context entirely. An
    agent cannot choose a peanut dish it was never shown, which removes a whole
    class of failure instead of catching it after the fact.
  * The kernel at `add_to_cart` is the actual guarantee, covering the case
    where a tool is called with an id the agent obtained some other way.

Filtering alone would be security by obscurity. Enforcement alone would work,
but would make the agent look incompetent: it would propose a dish, get
refused, apologise and try again, burning turns and user patience. Doing both
is what makes the agent appear to simply *know* the rules.

`include_unsafe=True` exists for the UI's "show everything" toggle and for the
eval harness, which must be able to prove the kernel still refuses an unsafe
dish even when one is deliberately surfaced.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..geo import Point, delivery_eta_minutes, resolve_destination
from ..models import Dish, Restaurant
from ..policy import DishFacts, Profile, diet_conflict, is_safe_for

#: Hard ceiling on rows returned to a model. Large tool results crowd out the
#: conversation and cost latency; past roughly this many options an agent also
#: starts choosing worse, not better.
MAX_RESULTS = 25


def dish_to_facts(dish: Dish) -> DishFacts:
    return DishFacts(
        id=dish.id,
        restaurant_id=dish.restaurant_id,
        name=dish.name,
        veg_type=dish.veg_type,
        jain_friendly=bool(dish.jain_friendly),
        spice_level=int(dish.spice_level or 0),
        allergens=frozenset(dish.allergens or []),
        price=int(dish.price),
        prep_minutes=int(dish.prep_minutes or 15),
    )


@dataclass(frozen=True, slots=True)
class DishHit:
    dish: Dish
    restaurant: Restaurant
    eta_minutes: int

    @property
    def is_available(self) -> bool:
        return bool(self.restaurant.is_open)


@dataclass(frozen=True, slots=True)
class RestaurantHit:
    """A restaurant plus the dishes that actually matched the search."""

    restaurant: Restaurant
    best_eta_minutes: int
    safe_dish_count: int
    sample_dishes: tuple[DishHit, ...] | list[DishHit] = ()
    note: str = ""


@dataclass(slots=True)
class BlockedMatch:
    """A dish the user asked for and may not have, with the reason.

    Carried out of search as structured data rather than prose so the caller
    cannot skim past it. The agent is instructed to state the reason before
    offering anything else; a sentence buried in a `note` field proved easy for
    a smaller model to ignore.
    """

    dish_id: str
    name: str
    reason: str


@dataclass(slots=True)
class RestaurantSearch:
    """Search results plus what was withheld and why."""

    hits: list[RestaurantHit]
    note: str = ""
    blocked: list[BlockedMatch] = field(default_factory=list)
    # Everything the profile removed from this result set, named or not. A
    # cuisine search ("chinese") matches no dish by name, so `blocked` stays
    # empty even when half the menu is off limits; this is the count that
    # makes that visible.
    # Reason -> how many dishes it removed. A single count would be a lie
    # waiting to happen: a vegetarian allergic to peanut has most of a menu
    # removed for being non-veg, and "69 dishes contain peanut" is false.
    excluded_by_reason: dict[str, int] = field(default_factory=dict)

    @property
    def excluded_count(self) -> int:
        return sum(self.excluded_by_reason.values())
    # Set when the user asked for a cuisine this city does not serve at all.
    # "No Chinese place delivers to Hyderabad" and "no Chinese dish fits your
    # budget" call for very different answers, and only the catalogue can tell
    # them apart.
    cuisine_unavailable: str = ""
    # True when that word nonetheless names dishes here, so the hits below are
    # a dish search standing in for the cuisine filter. Delhi lists no Biryani
    # restaurant and sells plenty of biryani; saying only the first half of
    # that is how an agent talks itself into giving up.
    cuisine_found_as_dish: bool = False

    def __iter__(self):  # keeps `for hit in results` working
        return iter(self.hits)

    def __len__(self) -> int:
        return len(self.hits)


def _query_terms(query: str) -> list[str]:
    """The phrase, then its own words, longest first.

    Searching the words is what rescues "chicken biryani": the phrase names no
    dish, but one of its words names a whole category the user cannot eat.
    Words of three characters or fewer are dropped -- "for", "and" and "two"
    match half the menu and would turn a precise answer into noise.
    """
    import re

    phrase = (query or "").strip()
    if not phrase:
        return []
    words = [w for w in re.split(r"[^\w]+", phrase.lower()) if len(w) > 3]
    words.sort(key=len, reverse=True)
    terms = [phrase]
    terms += [w for w in words if w != phrase.lower()]
    return terms[:4]


def _blocked_matches(dishes, profile: Profile) -> list[BlockedMatch]:
    """Explain, per dish, why this user cannot order it.

    Allergens are named before diet because an allergy is the more urgent fact
    and because a dish can breach both at once.
    """
    out: list[BlockedMatch] = []
    for dish in dishes:
        clash = sorted(set(dish.allergens or []) & frozenset(profile.allergens))
        if clash:
            reason = f"contains {', '.join(clash)}, which you avoid"
        elif diet_conflict(dish_to_facts(dish), profile.diet):
            reason = f"not {profile.diet}"
        else:
            continue
        out.append(BlockedMatch(dish_id=dish.id, name=dish.name, reason=reason))
    return out


def _diet_clause(diet: str):
    """SQL mirror of `policy.kernel.diet_conflict`.

    Kept deliberately narrow and tested against the kernel in
    `tests/test_catalog_filters.py`, because two implementations of one rule is
    exactly how a safety bug gets introduced later.
    """
    if diet == "veg":
        return Dish.veg_type == "veg"
    if diet == "jain":
        return and_(Dish.veg_type == "veg", Dish.jain_friendly.is_(True))
    if diet == "eggetarian":
        return Dish.veg_type.in_(("veg", "egg"))
    return None  # nonveg: no restriction


def _allergen_safe(dishes: Sequence[Dish], allergens: frozenset[str]) -> list[Dish]:
    """Allergen filtering happens in Python, not SQL.

    `allergens` is a JSON column so it has no portable containment operator
    across SQLite and Postgres. Filtering in Python costs a little memory and
    buys one implementation that is provably identical on both backends -- and
    it is the same set intersection the kernel performs, so the two cannot
    disagree.
    """
    if not allergens:
        return list(dishes)
    # Coerced rather than assumed: Profile is a frozen dataclass, which does
    # not enforce its own type hints, so a caller passing a plain list would
    # otherwise crash here on the set intersection.
    blocked = frozenset(allergens)
    return [d for d in dishes if not (set(d.allergens or []) & blocked)]


async def search_dishes(
    session: AsyncSession,
    *,
    profile: Profile,
    query: str | None = None,
    cuisine: str | None = None,
    city: str | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    max_spice_level: int | None = None,
    min_spice_level: int | None = None,
    veg_only: bool | None = None,
    open_only: bool = True,
    include_unsafe: bool = False,
    limit: int = MAX_RESULTS,
    destination: Point | None = None,
) -> list[DishHit]:
    """Search dishes, returning each with its computed delivery ETA."""
    city = city or profile.city
    destination = destination or resolve_destination(city)

    stmt: Select = (
        select(Dish, Restaurant)
        .join(Restaurant, Dish.restaurant_id == Restaurant.id)
    )

    if city:
        stmt = stmt.where(Restaurant.city == city)
    if open_only:
        stmt = stmt.where(Restaurant.is_open.is_(True))
    if cuisine:
        stmt = stmt.where(func.lower(Restaurant.cuisine) == cuisine.lower())
    if max_price is not None:
        stmt = stmt.where(Dish.price <= max_price)
    if min_rating is not None:
        stmt = stmt.where(Dish.rating >= min_rating)
    if max_spice_level is not None:
        stmt = stmt.where(Dish.spice_level <= max_spice_level)
    if min_spice_level is not None:
        stmt = stmt.where(Dish.spice_level >= min_spice_level)
    if veg_only:
        stmt = stmt.where(Dish.veg_type == "veg")

    if not include_unsafe:
        clause = _diet_clause(profile.diet)
        if clause is not None:
            stmt = stmt.where(clause)

    if query:
        pattern = f"%{query.strip().lower()}%"
        stmt = stmt.where(
            or_(
                func.lower(Dish.name).like(pattern),
                func.lower(Restaurant.name).like(pattern),
                func.lower(Restaurant.cuisine).like(pattern),
            )
        )

    # Over-fetch, because allergen and ETA filtering happen after the query and
    # would otherwise shrink an already-truncated page to almost nothing.
    stmt = stmt.order_by(Dish.rating.desc(), Dish.price.asc()).limit(limit * 12)

    rows = (await session.execute(stmt)).all()

    dishes = [row[0] for row in rows]
    restaurants = {row[1].id: row[1] for row in rows}

    if not include_unsafe:
        dishes = _allergen_safe(dishes, profile.allergens)

    hits: list[DishHit] = []
    for dish in dishes:
        restaurant = restaurants[dish.restaurant_id]
        eta = delivery_eta_minutes(
            dish.prep_minutes, Point(restaurant.lat, restaurant.lng), destination
        )
        if max_eta_minutes is not None and eta > max_eta_minutes:
            continue
        hits.append(DishHit(dish=dish, restaurant=restaurant, eta_minutes=eta))

    # Relevance ordering: when the user capped the ETA they care about speed;
    # otherwise rating, then price. Stable and explainable, not a magic score.
    if max_eta_minutes is not None:
        hits.sort(key=lambda h: (h.eta_minutes, -h.dish.rating, h.dish.price))
    else:
        hits.sort(key=lambda h: (-h.dish.rating, h.dish.price, h.eta_minutes))

    return hits[:limit]


async def cuisine_served_in(
    session: AsyncSession, cuisine: str, city: str | None
) -> bool:
    """Does any restaurant of this cuisine exist in this city, open or not?

    Deliberately ignores the profile, the budget and the opening hours: the
    question it answers is "do we cover this at all here", which is the one
    piece of context that tells an empty result set apart from a filter that
    was merely too tight.
    """
    stmt = select(func.count()).select_from(Restaurant).where(
        func.lower(Restaurant.cuisine) == cuisine.lower()
    )
    if city:
        stmt = stmt.where(func.lower(Restaurant.city) == city.lower())
    return bool((await session.execute(stmt)).scalar() or 0)


async def search_restaurants(
    session: AsyncSession,
    *,
    profile: Profile,
    query: str | None = None,
    cuisine: str | None = None,
    city: str | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    max_price: int | None = None,
    min_spice_level: int | None = None,
    max_spice_level: int | None = None,
    open_only: bool = True,
    limit: int = MAX_RESULTS,
    sample_size: int = 3,
) -> RestaurantSearch:
    """Restaurants that can satisfy this user, with matching dishes attached.

    Implemented on top of `search_dishes` and grouped, rather than as a second
    query. People do not ask for restaurants; they ask for food ("something
    spicy under 300 that arrives in 30 minutes") and the restaurant is an
    implementation detail. Searching dishes and grouping upwards means every
    constraint the user can say is expressible, and a restaurant can only
    appear if it has a dish that actually satisfies all of them.

    It also returns the matching dishes inline. Without that, an agent must
    call get_menu again just to find something orderable, which doubles the
    tool calls on the most common request in the product.

    Free-text `query` degrades rather than failing: a term that matches no
    name (users say "spicy", no dish is named that) retries without it and
    reports what it did in `note`, instead of claiming nothing is available.

    **Blocked matches are always reported**, not only when nothing safe turns
    up. An agent that is told "prawn curry" is unavailable will simply search
    "curry" instead, find something safe, and serve it without ever mentioning
    the allergy -- which is how a user ends up believing they ordered prawn.
    Comparing each search against the same search with `include_unsafe=True`
    costs one extra query and makes silent substitution visible to the caller
    every time it happens.
    """
    city = city or profile.city

    cuisine_unavailable = ""
    if cuisine and not await cuisine_served_in(session, cuisine, city):
        cuisine_unavailable = cuisine

    common = dict(
        profile=profile,
        cuisine=cuisine,
        city=city,
        max_price=max_price,
        min_rating=min_rating,
        max_eta_minutes=max_eta_minutes,
        min_spice_level=min_spice_level,
        max_spice_level=max_spice_level,
        open_only=open_only,
        limit=limit * 8,
    )

    hits = await search_dishes(session, query=query, **common)

    cuisine_found_as_dish = False
    if cuisine_unavailable and not hits:
        # Retry the dead end as a dish search before handing back an empty
        # list. An empty list is where a model either gives up or quietly
        # answers a different question, and both were observed.
        by_name = await search_dishes(
            session, **{**common, "cuisine": None, "query": cuisine}
        )
        if by_name:
            hits = by_name
            cuisine_found_as_dish = True

    # The same search with the safety filter off. One extra query buys an
    # honest answer to "what did you not show me, and why" for every search,
    # including the ones that carry no dish name at all.
    all_matches = await search_dishes(
        session, query=query, include_unsafe=True, **common
    )
    excluded_by_reason: dict[str, int] = {}
    for match in _blocked_matches([h.dish for h in all_matches], profile):
        excluded_by_reason[match.reason] = excluded_by_reason.get(match.reason, 0) + 1

    relaxed_note = ""
    blocked: list[BlockedMatch] = []

    name_matched = False
    if query:
        # The same search, without the safety filter. Anything present there
        # and absent here was removed for a profile reason -- price, rating and
        # ETA filters apply identically to both, so they cannot show up as a
        # false "blocked".
        #
        # The phrase is tried first, then its individual words. "Chicken
        # biryani" is named on no menu, but "chicken" is, and a vegetarian who
        # asks for it deserves to be told that chicken is the problem rather
        # than that we have never heard of the dish.
        for term in _query_terms(query):
            unsafe_matches = await search_dishes(
                session, query=term, include_unsafe=True, **common
            )
            if not unsafe_matches:
                continue

            # Anchored to the dish NAME, not to whatever the search matched.
            # Dish search also matches restaurant name and cuisine, so a
            # vegetarian asking for "dosa" at Dosa Junction would otherwise be
            # told that the chicken rolls are unavailable -- true, irrelevant,
            # and exactly the sort of noise that trains a user to skip
            # warnings.
            lowered = term.lower()
            named = [
                h.dish for h in unsafe_matches if lowered in (h.dish.name or "").lower()
            ]
            if not named:
                continue
            name_matched = True

            found = _blocked_matches(named, profile)
            if found:
                blocked = found
                break

    if not hits and query:
        # Nothing safe matched the term at all. Drop the term and offer the
        # best of what is left, rather than claiming we serve none of it.
        hits = await search_dishes(session, query=None, **common)

    if blocked:
        reasons = sorted({b.reason for b in blocked})
        names = sorted({b.name for b in blocked})[:3]
        relaxed_note = (
            f"{len(blocked)} dish(es) matching {query!r} exist here "
            f"({', '.join(names)}) but cannot be ordered: {'; '.join(reasons)}. "
            "Say this to the user plainly in one sentence BEFORE you offer "
            "anything else. Do not substitute silently."
        )
    elif query and not hits:
        relaxed_note = f"Nothing matching {query!r} is on any menu here."
    elif query and not name_matched:
        relaxed_note = (
            f"No dish is named {query!r}, so that word was treated as a hint rather "
            "than a name; everything else you asked for still applies. Say so when "
            "you answer."
        )

    grouped: dict[str, list[DishHit]] = {}
    for hit in hits:
        grouped.setdefault(hit.restaurant.id, []).append(hit)

    out: list[RestaurantHit] = []
    for dish_hits in grouped.values():
        dish_hits.sort(key=lambda h: (-float(h.dish.rating or 0), h.dish.price))
        restaurant = dish_hits[0].restaurant
        out.append(
            RestaurantHit(
                restaurant=restaurant,
                best_eta_minutes=min(h.eta_minutes for h in dish_hits),
                safe_dish_count=len(dish_hits),
                sample_dishes=dish_hits[:sample_size],
                note=relaxed_note,
            )
        )

    if max_eta_minutes is not None:
        out.sort(key=lambda r: (r.best_eta_minutes, -float(r.restaurant.rating or 0)))
    else:
        out.sort(key=lambda r: (-float(r.restaurant.rating or 0), r.best_eta_minutes))

    return RestaurantSearch(
        hits=out[:limit],
        note=relaxed_note,
        blocked=blocked,
        excluded_by_reason=excluded_by_reason,
        cuisine_unavailable=cuisine_unavailable,
        cuisine_found_as_dish=cuisine_found_as_dish,
    )


async def get_menu(
    session: AsyncSession,
    *,
    restaurant_id: str,
    profile: Profile,
    include_unsafe: bool = True,
) -> tuple[Restaurant | None, list[tuple[Dish, bool, list[str]]]]:
    """Full menu, each dish tagged with whether this user may order it.

    The menu returns unsafe dishes **flagged** rather than hidden, by default.
    Hiding them makes the agent unable to answer "do you have prawn curry?"
    truthfully, and an agent that cannot say "yes, but not for you" sounds
    evasive. The flag plus reasons lets it explain, and the kernel still refuses
    the add.
    """
    restaurant = await session.get(Restaurant, restaurant_id)
    if restaurant is None:
        return None, []

    dishes = list(
        (
            await session.execute(
                select(Dish)
                .where(Dish.restaurant_id == restaurant_id)
                .order_by(Dish.price.asc())
            )
        )
        .scalars()
        .all()
    )

    rows: list[tuple[Dish, bool, list[str]]] = []
    for dish in dishes:
        facts = dish_to_facts(dish)
        reasons: list[str] = []

        clash = set(facts.allergens) & profile.allergens
        if clash:
            reasons.append(f"contains {', '.join(sorted(clash))}")

        from ..policy import diet_conflict

        diet_reason = diet_conflict(facts, profile.diet)
        if diet_reason:
            reasons.append(diet_reason)

        safe = not reasons
        if safe or include_unsafe:
            rows.append((dish, safe, reasons))

    return restaurant, rows


async def suggest_alternatives(
    session: AsyncSession,
    *,
    rejected: Dish,
    profile: Profile,
    limit: int = 3,
) -> list[Dish]:
    """Safe dishes close to one the kernel just refused.

    This is what turns a guardrail from an obstacle into a feature. A bare
    refusal forces the agent to start searching again from nothing; returning
    near neighbours lets it say "that one has peanuts, but this is similar"
    in the very next sentence, which is what a good waiter does.

    Preference order: same restaurant first (the user already chose it), then
    similar price, then rating.
    """
    stmt = select(Dish).where(Dish.id != rejected.id)
    clause = _diet_clause(profile.diet)
    if clause is not None:
        stmt = stmt.where(clause)

    same_place = list(
        (
            await session.execute(
                stmt.where(Dish.restaurant_id == rejected.restaurant_id)
            )
        )
        .scalars()
        .all()
    )
    candidates = _allergen_safe(same_place, profile.allergens)

    if len(candidates) < limit:
        restaurant = await session.get(Restaurant, rejected.restaurant_id)
        if restaurant is not None:
            wider = list(
                (
                    await session.execute(
                        stmt.join(Restaurant, Dish.restaurant_id == Restaurant.id)
                        .where(
                            Restaurant.city == restaurant.city,
                            Restaurant.is_open.is_(True),
                        )
                        .limit(400)
                    )
                )
                .scalars()
                .all()
            )
            seen = {d.id for d in candidates}
            candidates += [
                d for d in _allergen_safe(wider, profile.allergens) if d.id not in seen
            ]

    candidates.sort(
        key=lambda d: (abs(d.price - rejected.price), -float(d.rating or 0))
    )
    return candidates[:limit]
