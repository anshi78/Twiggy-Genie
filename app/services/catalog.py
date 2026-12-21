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

from dataclasses import dataclass
from typing import Sequence

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..geo import Point, delivery_eta_minutes, resolve_destination
from ..models import Dish, Restaurant
from ..policy import DishFacts, Profile, is_safe_for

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
    return [d for d in dishes if not (set(d.allergens or []) & allergens)]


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
) -> list[RestaurantHit]:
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
    """
    city = city or profile.city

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

    relaxed_note = ""
    if not hits and query:
        # Distinguish "we do not serve this" from "we serve it but you cannot
        # eat it". Telling a shellfish-allergic user that prawn curry does not
        # exist is false, and it hides the reason they should actually know.
        unsafe_matches = await search_dishes(
            session, query=query, include_unsafe=True, **common
        )

        hits = await search_dishes(session, query=None, **common)

        if unsafe_matches:
            blocked = unsafe_matches[0].dish
            clash = sorted(set(blocked.allergens or []) & set(profile.allergens))
            if clash:
                why = f"they contain {', '.join(clash)}, which this user reacts to"
            else:
                why = f"they do not fit a {profile.diet} diet"
            relaxed_note = (
                f"{len(unsafe_matches)} dish(es) matching {query!r} exist here, but "
                f"{why}, so they cannot be ordered. Tell the user this plainly in one "
                "sentence before suggesting anything else, then offer the "
                "alternatives below."
            )
        elif hits:
            relaxed_note = (
                f"Nothing is named {query!r}, so that word was ignored; everything "
                "else you asked for still applies. Say so when you answer."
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

    return out[:limit]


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
