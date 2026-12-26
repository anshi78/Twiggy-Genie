"""Async database engine and session plumbing.

Connection pooling is the one place where "works locally" and "works on Vercel"
genuinely diverge, so it is handled explicitly rather than left to defaults.

A serverless function may be frozen immediately after it returns its response.
A pooled connection held across that freeze is not reusable on the next
invocation -- it points at a socket that the Postgres server has since torn
down, and the symptom is intermittent `connection was closed` errors that are
maddening to reproduce. We therefore use `NullPool` in production: every
request opens and closes its own connection, and Neon's own pooled endpoint
(`-pooler` in the hostname) absorbs the connection churn on the server side.

Locally, against SQLite, the default pool is fine and faster.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from .config import settings
from .models import Base


def _unwrap(url: str) -> str:
    """Undo the ways a connection string arrives wrapped rather than bare.

    Neon's dashboard offers the string inside a ready-to-run snippet --
    `psql 'postgresql://...'` -- and that is the button people press, because
    it is the one that looks like it gives you the whole command. Pasted into
    an env file it yields a value SQLAlchemy cannot parse, and the resulting
    `ArgumentError` names neither the variable nor the mistake.

    Shell quoting and a duplicated `DATABASE_URL=` are the same class of
    accident. All of it is cheap to undo and expensive to debug at 2am.
    """
    url = url.strip()
    if url.lower().startswith("database_url="):
        url = url[len("database_url=") :].strip()
    if url.lower().startswith("psql "):
        url = url[len("psql ") :].strip()
    for quote in ("'", '"'):
        if len(url) >= 2 and url.startswith(quote) and url.endswith(quote):
            url = url[1:-1].strip()
    return url


def _normalise(url: str) -> str:
    """Accept the DSN shapes hosting providers actually hand out.

    Neon's dashboard copies `postgresql://...` (and sometimes the legacy
    `postgres://`), neither of which names an async driver, so SQLAlchemy would
    pick psycopg2 and fail inside an async context. Rewriting here means the
    value can be pasted straight from the Neon console into Vercel without a
    footnote in the README that everyone skips.
    """
    url = _unwrap(url)

    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]

    if "+asyncpg" in url:
        # asyncpg speaks TLS through its own `ssl` argument and rejects
        # libpq-style query parameters outright.
        for bad in ("?sslmode=require", "&sslmode=require", "?ssl=true", "&ssl=true"):
            url = url.replace(bad, "")
        for bad in ("?channel_binding=require", "&channel_binding=require"):
            url = url.replace(bad, "")
    return url


def build_engine() -> AsyncEngine:
    url = _normalise(settings.database_url)
    kwargs: dict = {"echo": False, "future": True}

    if url.startswith("postgresql+asyncpg"):
        kwargs["poolclass"] = NullPool
        kwargs["connect_args"] = {
            "ssl": "require",
            # Neon routes through PgBouncer, which cannot serve server-side
            # prepared statements; asyncpg creates them by default.
            "statement_cache_size": 0,
        }
    else:
        kwargs["connect_args"] = {"check_same_thread": False}

    try:
        return create_async_engine(url, **kwargs)
    except ArgumentError as exc:
        # The stock message is "Could not parse SQLAlchemy URL from given URL
        # string", which names neither the setting nor the likely cause. Say
        # both, without echoing a value that contains a password.
        scheme = url.split(":", 1)[0] if ":" in url else ""
        saw = f"it begins {scheme!r}" if scheme else "it has no scheme at all"
        raise RuntimeError(
            f"DATABASE_URL is not a connection string ({saw}, "
            f"{len(url)} characters). Expected something starting "
            "'postgresql://' or 'sqlite+aiosqlite:///'. If you copied from the "
            "Neon dashboard, take the string itself rather than the psql "
            "command, and leave off the surrounding quotes."
        ) from exc


engine: AsyncEngine = build_engine()

SessionLocal = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency yielding a session that always closes."""
    async with SessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def session_scope() -> AsyncGenerator[AsyncSession, None]:
    """Session for code that is not inside a request (MCP tools, seeding)."""
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def create_schema() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
