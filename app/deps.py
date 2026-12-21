"""Shared FastAPI dependencies."""

from __future__ import annotations

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from .db import get_session
from .mcp_server.auth import resolve_token
from .models import User
from .security import decode_access_token

_UNAUTHORISED = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Not authenticated.",
    headers={"WWW-Authenticate": "Bearer"},
)


async def current_user(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> User:
    """Resolve the caller from an Authorization header.

    Accepts both credential types the product issues: a session JWT from the
    web UI, and an opaque MCP bearer token. One dependency handles both so the
    REST API and the MCP tools cannot drift apart on who a caller is -- the
    Genie UI and an external MCP client reach the same carts and orders.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise _UNAUTHORISED

    token = authorization.split(" ", 1)[1].strip()

    user_id = decode_access_token(token)
    if user_id:
        user = await session.get(User, user_id)
        if user is not None:
            return user

    api_user = await resolve_token(token)
    if api_user is not None:
        merged = await session.get(User, api_user.id)
        if merged is not None:
            return merged

    raise _UNAUTHORISED


async def optional_user(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> User | None:
    try:
        return await current_user(authorization, session)
    except HTTPException:
        return None
