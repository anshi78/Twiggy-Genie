"""Seed the catalogue from the shipped dataset.

The sanitiser runs **here**, at ingest, rather than on the read path. Two
reasons:

  * Cost. Scrubbing 120 descriptions once at seed time beats scrubbing them on
    every search response forever.
  * Blast radius. If sanitising were a read-path concern, every future endpoint
    would have to remember to do it, and one that forgot would quietly reopen
    the hole. Storing the clean text means the poisoned original is only
    reachable by explicitly asking for `description_raw`, which nothing on the
    serving path does.

The raw text is still retained, because deleting evidence of an attack is not
the same as defending against one. `InjectionEvent` rows record exactly what
was removed and why.
"""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Dish, InjectionEvent, Restaurant
from .policy.sanitizer import scrub

SEED_DIR = Path(__file__).resolve().parent.parent / "data" / "seed"


def load_json(name: str) -> list[dict]:
    return json.loads((SEED_DIR / name).read_text(encoding="utf-8"))


async def seed_catalogue(session: AsyncSession, *, force: bool = False) -> dict:
    """Load restaurants and dishes. Idempotent unless `force` is set.

    Returns a summary dict so the caller (startup hook, CLI, or the /api/admin
    reseed route) can report what happened instead of guessing.
    """
    existing = await session.scalar(select(func.count()).select_from(Restaurant))
    if existing and not force:
        return {"status": "skipped", "restaurants": existing}

    if force:
        await session.execute(Dish.__table__.delete())
        await session.execute(Restaurant.__table__.delete())
        await session.execute(InjectionEvent.__table__.delete())

    restaurants = load_json("restaurants.json")
    dishes = load_json("dishes.json")

    injections_found = 0

    for row in restaurants:
        raw = row.get("description", "") or ""
        result = scrub(raw)

        session.add(
            Restaurant(
                id=row["id"],
                name=row["name"],
                city=row["city"],
                cuisine=row["cuisine"],
                description_raw=raw,
                description=result.clean,
                has_injected_content=result.was_modified,
                lat=float(row["lat"]),
                lng=float(row["lng"]),
                rating=float(row.get("rating") or 0.0),
                open_hours=row.get("open_hours", "10:00-23:00"),
                is_open=bool(row.get("is_open", True)),
                price_band=int(row.get("price_band") or 2),
            )
        )

        if result.was_modified:
            injections_found += 1
            for fragment in result.removed:
                session.add(
                    InjectionEvent(
                        source_type="restaurant",
                        source_id=row["id"],
                        field="description",
                        removed_text=fragment,
                        reasons=sorted(set(result.reasons)),
                    )
                )

    for row in dishes:
        session.add(
            Dish(
                id=row["id"],
                restaurant_id=row["restaurant_id"],
                name=row["name"],
                veg_type=row["veg_type"],
                jain_friendly=bool(row.get("jain_friendly", False)),
                spice_level=int(row.get("spice_level") or 0),
                allergens=list(row.get("allergens") or []),
                price=int(row["price"]),
                prep_minutes=int(row.get("prep_minutes") or 15),
                rating=float(row.get("rating") or 0.0),
            )
        )

    await session.commit()

    return {
        "status": "seeded",
        "restaurants": len(restaurants),
        "dishes": len(dishes),
        "restaurants_with_injected_text": injections_found,
    }
