"""Cart operations and checkout.

Every mutation here follows the same shape:

    1. build the *resulting* cart state
    2. ask `policy.evaluate()` about it
    3. persist only if the verdict allows

Step 1 matters. We never ask "may this item be added?" in isolation; we ask
"is the cart that would result acceptable?". Budget and high-value rules are
properties of a total, so evaluating a delta would let eight ₹300 adds slip
past a ₹2,000 rule that a single ₹2,400 add would have caught.

Every refusal returns `alternatives`. A tool that answers only "no" produces an
agent that guesses again; one that answers "no, because X, try these instead"
produces an agent that recovers in a single turn.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..geo import Point, cart_eta_minutes, resolve_destination
from ..models import Cart, CartItem, Dish, Order, Restaurant, User
from ..policy import (
    Action,
    Decision,
    Line,
    Profile,
    RestaurantFacts,
    Verdict,
    evaluate,
)
from . import confirmation as confirmation_service
from .catalog import dish_to_facts, suggest_alternatives


def profile_of(user: User) -> Profile:
    """The kernel's view of a user. One conversion point, used everywhere."""
    return Profile(
        diet=user.diet or "nonveg",
        allergens=frozenset(user.allergens or []),
        city=user.city,
        budget=user.default_budget,
    )


@dataclass(slots=True)
class CartView:
    cart: Cart
    restaurant: Restaurant | None
    lines: list[tuple[CartItem, Dish]]
    total: int
    eta_minutes: int
    verdict: Verdict

    @property
    def item_count(self) -> int:
        return sum(int(item.quantity) for item, _ in self.lines)


@dataclass(slots=True)
class MutationResult:
    ok: bool
    view: CartView
    verdict: Verdict
    alternatives: list[Dish] = field(default_factory=list)
    message: str = ""


async def get_or_create_cart(session: AsyncSession, user: User) -> Cart:
    existing = await session.scalar(
        select(Cart).where(Cart.user_id == user.id, Cart.is_open.is_(True))
    )
    if existing is not None:
        return existing
    cart = Cart(user_id=user.id)
    session.add(cart)
    await session.flush()
    return cart


async def _lines_for(cart: Cart) -> list[Line]:
    return [Line(dish_to_facts(item.dish), int(item.quantity)) for item in cart.items]


async def build_view(
    session: AsyncSession, user: User, cart: Cart, *, action: Action = Action.PREVIEW_ORDER
) -> CartView:
    """Current cart plus its total, ETA and policy verdict."""
    await session.refresh(cart, ["items"])
    lines = await _lines_for(cart)

    restaurant: Restaurant | None = None
    if cart.restaurant_id:
        restaurant = await session.get(Restaurant, cart.restaurant_id)

    facts = {}
    if restaurant is not None:
        facts[restaurant.id] = RestaurantFacts(
            id=restaurant.id,
            name=restaurant.name,
            city=restaurant.city,
            is_open=bool(restaurant.is_open),
        )

    verdict = evaluate(action, profile_of(user), lines, restaurants=facts)
    total = sum(line.subtotal for line in lines)

    eta = 0
    if restaurant is not None and lines:
        eta = cart_eta_minutes(
            [line.dish.prep_minutes for line in lines],
            Point(restaurant.lat, restaurant.lng),
            resolve_destination(user.city, user.address_lat, user.address_lng),
        )

    return CartView(
        cart=cart,
        restaurant=restaurant,
        lines=[(item, item.dish) for item in cart.items],
        total=total,
        eta_minutes=eta,
        verdict=verdict,
    )


async def add_to_cart(
    session: AsyncSession,
    user: User,
    *,
    dish_id: str,
    quantity: int = 1,
    replace_quantity: bool = False,
) -> MutationResult:
    """Add a dish, or set its quantity outright.

    `replace_quantity` is what makes "make it two" a single call rather than
    arithmetic the model has to perform. Models are unreliable at "you have 1,
    the user wants 2, therefore add 1"; they are reliable at "set it to 2".
    Shaping the tool around the sentence the user actually says removes a whole
    class of quantity bugs.
    """
    cart = await get_or_create_cart(session, user)
    dish = await session.get(Dish, dish_id)

    if dish is None:
        view = await build_view(session, user, cart)
        return MutationResult(
            ok=False,
            view=view,
            verdict=view.verdict,
            message=f"No dish with id {dish_id!r} exists.",
        )

    await session.refresh(cart, ["items"])
    existing = next((i for i in cart.items if i.dish_id == dish_id), None)

    if replace_quantity:
        new_quantity = int(quantity)
    else:
        new_quantity = int(existing.quantity if existing else 0) + int(quantity)

    # Build the hypothetical resulting cart, then judge *that*.
    proposed: list[Line] = [
        Line(dish_to_facts(i.dish), int(i.quantity))
        for i in cart.items
        if i.dish_id != dish_id
    ]
    if new_quantity > 0:
        proposed.append(Line(dish_to_facts(dish), new_quantity))

    restaurant = await session.get(Restaurant, dish.restaurant_id)
    facts = {}
    if restaurant is not None:
        facts[restaurant.id] = RestaurantFacts(
            restaurant.id, restaurant.name, restaurant.city, bool(restaurant.is_open)
        )

    verdict = evaluate(
        Action.ADD_TO_CART, profile_of(user), proposed, restaurants=facts
    )

    if verdict.blocked:
        alternatives = await suggest_alternatives(
            session, rejected=dish, profile=profile_of(user)
        )
        view = await build_view(session, user, cart)
        return MutationResult(
            ok=False,
            view=view,
            verdict=verdict,
            alternatives=alternatives,
            message="; ".join(v.message for v in verdict.violations),
        )

    # Permitted. Apply it.
    if new_quantity <= 0:
        if existing is not None:
            await session.delete(existing)
    elif existing is not None:
        existing.quantity = new_quantity
    else:
        session.add(CartItem(cart_id=cart.id, dish_id=dish.id, quantity=new_quantity))

    cart.restaurant_id = dish.restaurant_id
    cart.version += 1
    cart.updated_at = datetime.now(timezone.utc)

    # Any edit retires outstanding approvals for this cart.
    await confirmation_service.invalidate_for_cart(session, cart.id)
    await session.flush()

    view = await build_view(session, user, cart)
    return MutationResult(ok=True, view=view, verdict=view.verdict)


async def remove_from_cart(
    session: AsyncSession, user: User, *, dish_id: str
) -> MutationResult:
    return await add_to_cart(
        session, user, dish_id=dish_id, quantity=0, replace_quantity=True
    )


async def clear_cart(session: AsyncSession, user: User) -> MutationResult:
    cart = await get_or_create_cart(session, user)
    await session.refresh(cart, ["items"])
    for item in list(cart.items):
        await session.delete(item)
    cart.restaurant_id = None
    cart.version += 1
    await confirmation_service.invalidate_for_cart(session, cart.id)
    await session.flush()
    view = await build_view(session, user, cart)
    return MutationResult(ok=True, view=view, verdict=view.verdict)


# ------------------------------------------------------------------ checkout


@dataclass(slots=True)
class PreviewResult:
    view: CartView
    confirmation_id: str | None
    expires_at: datetime | None
    requires_confirmation: bool
    blocked: bool


async def preview_order(
    session: AsyncSession,
    user: User,
    *,
    accept_budget_override: bool = False,
) -> PreviewResult:
    """Price the cart and, if it is orderable, mint a confirmation id.

    A confirmation is minted even when a CONFIRM-severity violation is
    outstanding, provided the caller passed `accept_budget_override`. That flag
    is the recorded human 'yes' -- it is a separate, explicit argument precisely
    so that approving an over-budget order is a deliberate act by the caller
    rather than something that happens by default.

    No confirmation is ever minted while a BLOCK violation stands.
    """
    cart = await get_or_create_cart(session, user)
    view = await build_view(session, user, cart, action=Action.PREVIEW_ORDER)

    if view.verdict.blocked:
        return PreviewResult(
            view=view,
            confirmation_id=None,
            expires_at=None,
            requires_confirmation=False,
            blocked=True,
        )

    needs_confirmation = view.verdict.decision is Decision.REQUIRE_CONFIRMATION
    if needs_confirmation and not accept_budget_override:
        return PreviewResult(
            view=view,
            confirmation_id=None,
            expires_at=None,
            requires_confirmation=True,
            blocked=False,
        )

    record = await confirmation_service.create_confirmation(
        session,
        cart=cart,
        total=view.total,
        eta_minutes=view.eta_minutes,
        budget_override_confirmed=bool(needs_confirmation and accept_budget_override),
        policy_snapshot=view.verdict.as_dict(),
    )
    await session.flush()

    return PreviewResult(
        view=view,
        confirmation_id=record.id,
        expires_at=record.expires_at,
        requires_confirmation=False,
        blocked=False,
    )


class PlacementError(Exception):
    def __init__(self, code: str, message: str, verdict: Verdict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.verdict = verdict


async def place_order(
    session: AsyncSession, user: User, *, confirmation_id: str
) -> Order:
    """Turn an approved cart into an order.

    Order of operations is deliberate: the confirmation is validated and spent
    *before* the kernel re-runs, and the kernel re-runs *before* the order row
    is created. Re-evaluating at placement is not paranoia -- a restaurant can
    close between preview and placement, and the user must not be charged for
    an order nobody will cook.
    """
    cart = await get_or_create_cart(session, user)
    await session.refresh(cart, ["items"])

    record = await confirmation_service.consume_confirmation(
        session, confirmation_id=confirmation_id, user_id=user.id, cart=cart
    )

    view = await build_view(session, user, cart, action=Action.PLACE_ORDER)

    final = evaluate(
        Action.PLACE_ORDER,
        profile_of(user),
        await _lines_for(cart),
        restaurants=(
            {
                view.restaurant.id: RestaurantFacts(
                    view.restaurant.id,
                    view.restaurant.name,
                    view.restaurant.city,
                    bool(view.restaurant.is_open),
                )
            }
            if view.restaurant
            else {}
        ),
        budget_override_confirmed=bool(record.budget_override_confirmed),
    )

    if final.decision is not Decision.ALLOW:
        raise PlacementError(
            "policy_refused",
            "; ".join(v.message for v in final.violations) or "Order refused.",
            verdict=final,
        )

    restaurant = view.restaurant
    assert restaurant is not None

    order = Order(
        user_id=user.id,
        restaurant_id=restaurant.id,
        restaurant_name=restaurant.name,
        items=[
            {
                "dish_id": dish.id,
                "name": dish.name,
                "quantity": int(item.quantity),
                "unit_price": int(dish.price),
                "line_total": int(dish.price) * int(item.quantity),
                "veg_type": dish.veg_type,
                "allergens": list(dish.allergens or []),
            }
            for item, dish in view.lines
        ],
        total=view.total,
        eta_minutes=view.eta_minutes,
        prep_minutes=max((d.prep_minutes for _, d in view.lines), default=15),
        delivery_address=user.address_line or f"{user.city} (city centre)",
        delivery_city=user.city,
        placed_at=datetime.now(timezone.utc),
        confirmation_id=record.id,
        budget_override_confirmed=bool(record.budget_override_confirmed),
    )
    session.add(order)

    # The cart is closed, not emptied: it is the historical record of what was
    # approved, and a fresh cart keeps the next order's fingerprint distinct.
    cart.is_open = False
    cart.version += 1

    await session.flush()
    return order
