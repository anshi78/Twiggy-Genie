"""Prove a DATABASE_URL works before trusting it to a deploy.

A bad connection string fails inside a Vercel build log, where the traceback is
truncated and a redeploy costs minutes. Running the same three operations the
application performs on cold start -- connect, create schema, seed -- against
the string on your own machine turns that into a ten-second check with a full
traceback.

Usage:
    python scripts/check_db.py "postgresql://user:pw@ep-x-pooler.../neondb?sslmode=require"

or, to check whatever is already configured:
    python scripts/check_db.py

The connection string is never echoed back in full: only the host and database
name are printed, so this is safe to run while someone is watching your screen.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def redact(url: str) -> str:
    """Host and database only. Credentials never reach stdout.

    This function printed a password once. The string was wrapped in Neon's
    `psql '...'` snippet, so `urlparse` found no hostname, and the fallback
    branch printed `parts.path` -- which, for an unparseable string, is the
    whole thing. The lesson is that a redactor must never have a branch that
    echoes input it failed to understand: when parsing fails, say only that.
    """
    from app.db import _unwrap

    try:
        parts = urlparse(_unwrap(url))
    except ValueError:
        parts = None

    if parts is None or not parts.hostname:
        return f"<unrecognised, {len(url)} characters>"

    database = (parts.path or "").rsplit("/", 1)[-1]
    return f"{parts.hostname}/{database}" if database else parts.hostname


async def main() -> int:
    raw = sys.argv[1] if len(sys.argv) > 1 else ""
    if raw:
        # Set before importing app.config, which reads the environment once.
        os.environ["DATABASE_URL"] = raw

    from sqlalchemy import func, select

    from app.config import settings
    from app.db import _normalise, build_engine
    from app.models import Dish, Restaurant
    from app.seed import seed_catalogue

    url = settings.database_url
    print(f"target   : {redact(url)}")

    normalised = _normalise(url)
    driver = normalised.split("://", 1)[0]
    print(f"driver   : {driver}")

    if driver.startswith("sqlite"):
        print(
            "\nThis is SQLite, not Postgres. Serverless filesystems are ephemeral,\n"
            "so orders would vanish between requests. Pass the Neon string as an\n"
            "argument, or set DATABASE_URL in .env."
        )
        return 1

    if "-pooler" not in normalised:
        print(
            "warning  : hostname has no '-pooler'. Neon's direct endpoint opens a\n"
            "           fresh backend per connection; with NullPool that is a lot of\n"
            "           churn. Prefer the pooled string from the Neon dashboard."
        )

    engine = build_engine()

    started = time.perf_counter()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: None)
    except Exception as exc:  # noqa: BLE001 - the whole point is to show it
        print(f"\nFAILED to connect: {type(exc).__name__}: {exc}")
        return 1
    print(f"connect  : ok ({(time.perf_counter() - started) * 1000:.0f} ms)")

    from app.db import create_schema, session_scope

    try:
        await create_schema()
    except Exception as exc:  # noqa: BLE001
        print(f"\nFAILED to create schema: {type(exc).__name__}: {exc}")
        return 1
    print("schema   : ok")

    try:
        async with session_scope() as session:
            summary = await seed_catalogue(session)
        async with session_scope() as session:
            restaurants = await session.scalar(
                select(func.count()).select_from(Restaurant)
            )
            dishes = await session.scalar(select(func.count()).select_from(Dish))
    except Exception as exc:  # noqa: BLE001
        print(f"\nFAILED to seed: {type(exc).__name__}: {exc}")
        return 1

    print(f"seed     : {summary['status']}")
    print(f"catalogue: {restaurants} restaurants, {dishes} dishes")

    await engine.dispose()

    if not restaurants or not dishes:
        print("\nThe catalogue is empty. A deploy against this database would serve "
              "nothing.")
        return 1

    print("\nThis database is ready to deploy against.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
