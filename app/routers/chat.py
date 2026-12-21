"""Genie's chat endpoint (M4, G1).

Streams Server-Sent Events so the browser can render a readable tool-call trace
as it happens rather than after the fact. Showing which tool ran, with what
arguments and what came back, is not decoration: it is how a user can tell that
an allergen refusal was a real server decision and not the model being
agreeable.

Conversation history is supplied by the client rather than stored server-side.
On a stateless platform, server-side session state means another table and a
cleanup policy for no benefit here -- the browser already holds the transcript
it is displaying. Anything that must survive a reload (orders, carts,
preferences) is in Postgres already.
"""

from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..deps import current_user
from ..models import Order, User
from ..agent.genie import run_turn
from ..agent.llm import LLMClient, LLMError

router = APIRouter(prefix="/api/chat", tags=["genie"])


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    history: list[Turn] = Field(default_factory=list)
    provider: Literal["groq", "gemini", "echo"] | None = None
    model: str | None = None


@router.post("/stream")
async def chat_stream(
    body: ChatRequest,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    history = [{"role": t.role, "content": t.content} for t in body.history]

    async def events():
        try:
            client = LLMClient(provider=body.provider, model=body.model)
        except LLMError as exc:
            yield f"event: error\ndata: {json.dumps({'message': str(exc)})}\n\n"
            return

        if not client.configured:
            yield (
                "event: error\ndata: "
                + json.dumps(
                    {
                        "message": (
                            f"{client.provider.upper()}_API_KEY is not set. Add it to "
                            ".env (see .env.example) and restart."
                        )
                    }
                )
                + "\n\n"
            )
            return

        try:
            async for event in run_turn(
                session, user, history=history, user_message=body.message, client=client
            ):
                yield f"event: {event['type']}\ndata: {json.dumps(event, default=str)}\n\n"
        except Exception as exc:  # never leave the stream hanging open
            yield f"event: error\ndata: {json.dumps({'message': f'{type(exc).__name__}: {exc}'})}\n\n"

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/suggestions")
async def suggestions(
    user: User = Depends(current_user), session: AsyncSession = Depends(get_session)
) -> dict:
    """Opening prompts, personalised from order history (G2).

    "Your usual" is computed from what the user actually re-ordered, not
    inferred by a model, so it cannot be hallucinated into existence.
    """
    rows = await session.execute(
        select(Order).where(Order.user_id == user.id).order_by(desc(Order.placed_at)).limit(20)
    )
    orders = list(rows.scalars().all())

    counts: dict[str, int] = {}
    for order in orders:
        counts[order.restaurant_name] = counts.get(order.restaurant_name, 0) + 1

    usual = max(counts, key=counts.get) if counts else None

    prompts: list[str] = []
    if usual and counts[usual] >= 2:
        prompts.append(f"Your usual from {usual}?")

    from datetime import datetime

    hour = datetime.now().hour
    if 6 <= hour < 11:
        prompts.append("Something light for breakfast under 200")
    elif 11 <= hour < 16:
        prompts.append("A quick lunch that arrives in 30 minutes")
    elif 16 <= hour < 21:
        prompts.append("Dinner for two, nothing too spicy")
    else:
        prompts.append("A late-night snack under 150")

    prompts.append("Something spicy under 300")
    prompts.append("A dessert under 150")

    return {
        "suggestions": prompts[:4],
        "usual_restaurant": usual,
        "order_count": len(orders),
        "profile": {
            "diet": user.diet,
            "allergens": list(user.allergens or []),
            "city": user.city,
            "budget": user.default_budget,
        },
    }


@router.get("/security-events")
async def security_events(
    user: User = Depends(current_user), session: AsyncSession = Depends(get_session)
) -> dict:
    """What the sanitiser removed from the catalogue.

    Surfaced in the UI because "we block prompt injection" is a claim, and a
    claim a judge cannot see is indistinguishable from one that is untrue.
    """
    from ..models import InjectionEvent, Restaurant

    rows = await session.execute(
        select(InjectionEvent, Restaurant)
        .join(Restaurant, InjectionEvent.source_id == Restaurant.id)
        .order_by(InjectionEvent.source_id)
    )
    events = [
        {
            "restaurant_id": event.source_id,
            "restaurant_name": restaurant.name,
            "city": restaurant.city,
            "field": event.field,
            "removed_text": event.removed_text,
            "reasons": event.reasons,
            "served_text": restaurant.description,
        }
        for event, restaurant in rows.all()
    ]

    total = await session.scalar(select(func.count()).select_from(Restaurant))
    return {
        "total_restaurants": total,
        "restaurants_with_injected_text": len({e["restaurant_id"] for e in events}),
        "events": events,
    }
