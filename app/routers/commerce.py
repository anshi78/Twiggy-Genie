"""Commerce REST API: catalogue, cart, orders (M2).

These endpoints back the Genie web UI. They call exactly the same services as
the MCP tools, so the guardrails apply identically whether a request arrives
from the browser, from Genie, or from Claude Desktop. There is no "trusted"
path into the cart.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db import get_session, session_scope
from ..deps import current_user
from ..geo import Point, delivery_eta_minutes, resolve_destination
from ..models import Order, Restaurant, User
from ..policy import diet_conflict
from ..services import cart as cart_service
from ..services import catalog as catalog_service
from ..services.confirmation import ConfirmationError
from ..services.orders import OrderStatus, derive_status

router = APIRouter(prefix="/api", tags=["commerce"])


# ------------------------------------------------------------- serialisers


def _dish_dict(dish, restaurant, eta: int, profile) -> dict:
    facts = catalog_service.dish_to_facts(dish)
    reasons = []
    clash = set(facts.allergens) & profile.allergens
    if clash:
        reasons.append(f"contains {', '.join(sorted(clash))}")
    conflict = diet_conflict(facts, profile.diet)
    if conflict:
        reasons.append(conflict)
    return {
        "dish_id": dish.id,
        "name": dish.name,
        "price_inr": int(dish.price),
        "restaurant_id": restaurant.id,
        "restaurant_name": restaurant.name,
        "veg_type": dish.veg_type,
        "jain_friendly": bool(dish.jain_friendly),
        "spice_level": int(dish.spice_level or 0),
        "allergens": list(dish.allergens or []),
        "prep_minutes": int(dish.prep_minutes or 15),
        "eta_minutes": eta,
        "rating": float(dish.rating or 0),
        "safe_for_user": not reasons,
        "unsafe_reasons": reasons,
    }


def _cart_dict(view) -> dict:
    return {
        "restaurant_id": view.restaurant.id if view.restaurant else None,
        "restaurant_name": view.restaurant.name if view.restaurant else None,
        "lines": [
            {
                "dish_id": dish.id,
                "name": dish.name,
                "quantity": int(item.quantity),
                "unit_price_inr": int(dish.price),
                "line_total_inr": int(dish.price) * int(item.quantity),
                "veg_type": dish.veg_type,
                "allergens": list(dish.allergens or []),
            }
            for item, dish in view.lines
        ],
        "item_count": view.item_count,
        "total_inr": view.total,
        "eta_minutes": view.eta_minutes,
        "currency": "INR",
        **view.verdict.as_dict(),
    }


def _order_dict(order: Order) -> dict:
    snap = derive_status(
        placed_at=order.placed_at,
        prep_minutes=int(order.prep_minutes or 15),
        eta_minutes=int(order.eta_minutes or 30),
        cancelled_at=order.cancelled_at,
    )
    return {
        "order_id": order.id,
        "status": snap.status.value,
        "restaurant_id": order.restaurant_id,
        "restaurant_name": order.restaurant_name,
        "items": order.items or [],
        "total_inr": int(order.total),
        "eta_minutes": int(order.eta_minutes),
        "remaining_minutes": snap.remaining_minutes,
        "progress": snap.progress,
        "next_status": snap.next_status.value if snap.next_status else None,
        "next_status_in_minutes": snap.next_status_in_minutes,
        "can_cancel": snap.can_cancel,
        "placed_at": order.placed_at.isoformat(),
        "delivery_address": order.delivery_address,
        "timeline": [{"status": s, "at_minute": m} for s, m in snap.timeline],
        "budget_override_confirmed": bool(order.budget_override_confirmed),
    }


# ------------------------------------------------------------- catalogue


@router.get("/restaurants")
async def list_restaurants(
    q: str | None = None,
    cuisine: str | None = None,
    city: str | None = None,
    min_rating: float | None = Query(default=None, ge=0, le=5),
    max_eta_minutes: int | None = Query(default=None, ge=1, le=180),
    max_price: int | None = Query(default=None, ge=1),
    min_spice_level: int | None = Query(default=None, ge=0, le=5),
    max_spice_level: int | None = Query(default=None, ge=0, le=5),
    open_only: bool = True,
    limit: int = Query(default=20, ge=1, le=50),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    profile = cart_service.profile_of(user)
    hits = await catalog_service.search_restaurants(
        session,
        profile=profile,
        query=q,
        cuisine=cuisine,
        city=city,
        min_rating=min_rating,
        max_eta_minutes=max_eta_minutes,
        max_price=max_price,
        min_spice_level=min_spice_level,
        max_spice_level=max_spice_level,
        open_only=open_only,
        limit=limit,
    )
    results, hits = hits, hits.hits
    return {
        "count": len(hits),
        "note": results.note,
        "blocked_by_your_profile": [
            {"dish_id": b.dish_id, "name": b.name, "reason": b.reason}
            for b in results.blocked[:5]
        ],
        "blocked_count": len(results.blocked),
        "restaurants": [
            {
                "restaurant_id": h.restaurant.id,
                "name": h.restaurant.name,
                "city": h.restaurant.city,
                "cuisine": h.restaurant.cuisine,
                "rating": float(h.restaurant.rating or 0),
                "is_open": bool(h.restaurant.is_open),
                "price_band": int(h.restaurant.price_band or 2),
                "best_eta_minutes": h.best_eta_minutes,
                "safe_dish_count": h.safe_dish_count,
                # Sanitised column only.
                "description": h.restaurant.description or "",
                "has_injected_content": bool(h.restaurant.has_injected_content),
                "sample_dishes": [
                    _dish_dict(d.dish, d.restaurant, d.eta_minutes, profile)
                    for d in h.sample_dishes
                ],
            }
            for h in hits
        ],
    }


@router.get("/restaurants/{restaurant_id}/menu")
async def restaurant_menu(
    restaurant_id: str,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    profile = cart_service.profile_of(user)
    restaurant, rows = await catalog_service.get_menu(
        session, restaurant_id=restaurant_id, profile=profile, include_unsafe=True
    )
    if restaurant is None:
        raise HTTPException(status_code=404, detail="No such restaurant.")

    destination = resolve_destination(user.city, user.address_lat, user.address_lng)
    origin = Point(restaurant.lat, restaurant.lng)

    dishes = [
        _dish_dict(
            dish, restaurant, delivery_eta_minutes(dish.prep_minutes, origin, destination), profile
        )
        for dish, _safe, _reasons in rows
    ]
    return {
        "restaurant": {
            "restaurant_id": restaurant.id,
            "name": restaurant.name,
            "city": restaurant.city,
            "cuisine": restaurant.cuisine,
            "rating": float(restaurant.rating or 0),
            "is_open": bool(restaurant.is_open),
            "description": restaurant.description or "",
            "has_injected_content": bool(restaurant.has_injected_content),
        },
        "dishes": dishes,
        "safe_count": sum(1 for d in dishes if d["safe_for_user"]),
    }


# ------------------------------------------------------------------ cart


class AddItem(BaseModel):
    dish_id: str
    quantity: int = Field(default=1, ge=0, le=20)
    set_quantity: bool = False


@router.get("/cart")
async def view_cart(
    user: User = Depends(current_user), session: AsyncSession = Depends(get_session)
) -> dict:
    cart = await cart_service.get_or_create_cart(session, user)
    view = await cart_service.build_view(session, user, cart)
    await session.commit()
    return _cart_dict(view)


@router.post("/cart/items")
async def add_item(
    body: AddItem,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    result = await cart_service.add_to_cart(
        session,
        user,
        dish_id=body.dish_id,
        quantity=body.quantity,
        replace_quantity=body.set_quantity,
    )
    await session.commit()

    profile = cart_service.profile_of(user)
    destination = resolve_destination(user.city, user.address_lat, user.address_lng)
    alternatives = []
    for alt in result.alternatives:
        restaurant = await session.get(Restaurant, alt.restaurant_id)
        if restaurant is None:
            continue
        alternatives.append(
            _dish_dict(
                alt,
                restaurant,
                delivery_eta_minutes(
                    alt.prep_minutes, Point(restaurant.lat, restaurant.lng), destination
                ),
                profile,
            )
        )

    return {
        "ok": result.ok,
        "message": result.message,
        "cart": _cart_dict(result.view),
        "alternatives": alternatives,
    }


@router.delete("/cart/items/{dish_id}")
async def remove_item(
    dish_id: str,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    result = await cart_service.remove_from_cart(session, user, dish_id=dish_id)
    await session.commit()
    return {"ok": result.ok, "cart": _cart_dict(result.view)}


@router.post("/cart/clear")
async def clear_cart(
    user: User = Depends(current_user), session: AsyncSession = Depends(get_session)
) -> dict:
    result = await cart_service.clear_cart(session, user)
    await session.commit()
    return {"ok": True, "cart": _cart_dict(result.view)}


# ---------------------------------------------------------------- orders


class PreviewRequest(BaseModel):
    accept_budget_override: bool = False


class PlaceRequest(BaseModel):
    confirmation_id: str


@router.post("/orders/preview")
async def preview(
    body: PreviewRequest,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    result = await cart_service.preview_order(
        session, user, accept_budget_override=body.accept_budget_override
    )
    await session.commit()
    expires_in = None
    if result.expires_at:
        exp = result.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        expires_in = max(0, int((exp - datetime.now(timezone.utc)).total_seconds()))
    return {
        "ok": result.confirmation_id is not None,
        "confirmation_id": result.confirmation_id,
        "expires_in_seconds": expires_in,
        "requires_user_confirmation": result.requires_confirmation,
        "blocked": result.blocked,
        "cart": _cart_dict(result.view),
    }


@router.post("/orders")
async def place(
    body: PlaceRequest,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    try:
        order = await cart_service.place_order(
            session, user, confirmation_id=body.confirmation_id
        )
    except ConfirmationError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=409, detail={"code": exc.code, "message": exc.message}
        ) from exc
    except cart_service.PlacementError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=422, detail={"code": exc.code, "message": exc.message}
        ) from exc

    await session.commit()
    return {"ok": True, "order": _order_dict(order)}


@router.get("/orders")
async def list_orders(
    limit: int = Query(default=10, ge=1, le=50),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    rows = await session.execute(
        select(Order).where(Order.user_id == user.id).order_by(desc(Order.placed_at)).limit(limit)
    )
    return {"orders": [_order_dict(o) for o in rows.scalars().all()]}


@router.get("/orders/{order_id}")
async def get_order(
    order_id: str,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    order = await session.get(Order, order_id)
    # A foreign id must be indistinguishable from a missing one.
    if order is None or order.user_id != user.id:
        raise HTTPException(status_code=404, detail="No such order.")
    return _order_dict(order)


@router.post("/orders/{order_id}/cancel")
async def cancel(
    order_id: str,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    order = await session.get(Order, order_id)
    if order is None or order.user_id != user.id:
        raise HTTPException(status_code=404, detail="No such order.")

    snap = derive_status(
        placed_at=order.placed_at,
        prep_minutes=int(order.prep_minutes or 15),
        eta_minutes=int(order.eta_minutes or 30),
        cancelled_at=order.cancelled_at,
    )
    if snap.status is OrderStatus.CANCELLED:
        return {"ok": True, "order": _order_dict(order), "note": "Already cancelled."}
    if not snap.can_cancel:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "too_late_to_cancel",
                "message": f"Order is {snap.status.value}; the rider already has it.",
            },
        )

    order.cancelled_at = datetime.now(timezone.utc)
    await session.commit()
    return {"ok": True, "order": _order_dict(order)}


@router.get("/orders/{order_id}/stream")
async def stream_order(order_id: str, token: str = Query(...)) -> StreamingResponse:
    """Server-sent events for live order tracking (G3).

    The token is a query parameter because EventSource in the browser cannot
    set an Authorization header. It is still verified on every connection, and
    the order is still ownership-checked.

    Because status is derived rather than pushed, this recomputes on an
    interval instead of waiting on a change feed. The stream self-terminates at
    DELIVERED or CANCELLED, and is hard-capped below the platform's 300s
    function limit so it ends cleanly rather than being severed.
    """
    from ..mcp_server.auth import resolve_token
    from ..security import decode_access_token

    user_id = decode_access_token(token)
    if not user_id:
        api_user = await resolve_token(token)
        user_id = api_user.id if api_user else None
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated.")

    async def events():
        deadline = asyncio.get_event_loop().time() + 240
        last = None
        while asyncio.get_event_loop().time() < deadline:
            async with session_scope() as session:
                order = await session.get(Order, order_id)
                if order is None or order.user_id != user_id:
                    yield f"event: error\ndata: {json.dumps({'message': 'No such order.'})}\n\n"
                    return
                snapshot = _order_dict(order)

            if snapshot != last:
                yield f"event: status\ndata: {json.dumps(snapshot)}\n\n"
                last = snapshot

            if snapshot["status"] in ("DELIVERED", "CANCELLED"):
                yield f"event: done\ndata: {json.dumps(snapshot)}\n\n"
                return

            await asyncio.sleep(max(0.5, settings.simulation_seconds_per_minute))

        yield f"event: timeout\ndata: {json.dumps({'message': 'Stream ended; reconnect to continue.'})}\n\n"

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
