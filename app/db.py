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

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from .config import settings
from .models import Base


def _normalise(url: str) -> str:
    """Accept the DSN shapes hosting providers actually hand out.

    Neon's dashboard copies `postgresql://...` (and sometimes the legacy
    `postgres://`), neither of which names an async driver, so SQLAlchemy would
    pick psycopg2 and fail inside an async context. Rewriting here means the
    value can be pasted straight from the Neon console into Vercel without a
    footnote in the README that everyone skips.
    """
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

    return create_async_engine(url, **kwargs)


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
