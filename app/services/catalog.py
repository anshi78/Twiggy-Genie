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
    open_only: bool = True,
    limit: int = MAX_RESULTS,
) -> list[tuple[Restaurant, int, int]]:
    """Restaurants with `(restaurant, best_eta, safe_dish_count)`.

    `safe_dish_count` is the number of dishes on that menu this specific user
    can actually eat. A restaurant with zero is dropped: suggesting a steakhouse
    to a Jain user is worse than returning fewer results.
    """
    city = city or profile.city
    destination = resolve_destination(city)

    stmt: Select = select(Restaurant)
    if city:
        stmt = stmt.where(Restaurant.city == city)
    if open_only:
        stmt = stmt.where(Restaurant.is_open.is_(True))
    if cuisine:
        stmt = stmt.where(func.lower(Restaurant.cuisine) == cuisine.lower())
    if min_rating is not None:
        stmt = stmt.where(Restaurant.rating >= min_rating)
    if query:
        pattern = f"%{query.strip().lower()}%"
        stmt = stmt.where(
            or_(
                func.lower(Restaurant.name).like(pattern),
                func.lower(Restaurant.cuisine).like(pattern),
            )
        )

    restaurants = list((await session.execute(stmt)).scalars().all())
    if not restaurants:
        return []

    ids = [r.id for r in restaurants]
    dish_rows = list(
        (await session.execute(select(Dish).where(Dish.restaurant_id.in_(ids))))
        .scalars()
        .all()
    )

    by_restaurant: dict[str, list[Dish]] = {}
    for dish in dish_rows:
        by_restaurant.setdefault(dish.restaurant_id, []).append(dish)

    out: list[tuple[Restaurant, int, int]] = []
    for restaurant in restaurants:
        menu = by_restaurant.get(restaurant.id, [])
        safe = [d for d in menu if is_safe_for(dish_to_facts(d), profile)]
        if not safe:
            continue
        best_eta = min(
            delivery_eta_minutes(
                d.prep_minutes, Point(restaurant.lat, restaurant.lng), destination
            )
            for d in safe
        )
        if max_eta_minutes is not None and best_eta > max_eta_minutes:
            continue
        out.append((restaurant, best_eta, len(safe)))

    out.sort(key=lambda row: (-row[0].rating, row[1]))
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
