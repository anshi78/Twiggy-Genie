"""Per-user bearer authentication for the MCP endpoint.

The SDK's `TokenVerifier` protocol is the hook: `streamable_http_app()` runs
bearer middleware that calls `verify_token` on every request, and refuses the
call if it returns None. We therefore never write an auth check inside a tool
body, and no tool can be reached unauthenticated by being forgotten.

The verified caller is read back inside a tool through
`get_access_token().subject`. That is a contextvar set per request by the
middleware, which is exactly the isolation serverless needs: concurrent
requests in one process each see their own caller, and no user id is ever
passed as a tool argument where a model could alter it.

That last point is the whole design. If `user_id` were a tool parameter, an
injected instruction could ask the model to pass somebody else's. Here the
identity comes from the bearer token and nothing the model emits can change it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from mcp.server.auth.provider import AccessToken, TokenVerifier
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db import session_scope
from ..models import ApiToken, User
from ..security import hash_api_token, mint_api_token

#: Scope every Twiggy token carries. Single scope by design: this server has
#: one audience and inventing a scope taxonomy nobody checks is theatre.
TWIGGY_SCOPE = "twiggy:order"


async def issue_token_for_user(
    session: AsyncSession, user: User, *, label: str = "mcp"
) -> str:
    """Mint a bearer token and return the plaintext exactly once."""
    plaintext, digest = mint_api_token()
    session.add(
        ApiToken(
            user_id=user.id,
            token_hash=digest,
            label=label,
            expires_at=datetime.now(timezone.utc)
            + timedelta(minutes=settings.mcp_token_ttl_minutes),
        )
    )
    await session.flush()
    return plaintext


async def resolve_token(token: str) -> User | None:
    """Look up the live user behind a bearer token, or None."""
    digest = hash_api_token(token)
    async with session_scope() as session:
        record = await session.scalar(
            select(ApiToken).where(ApiToken.token_hash == digest)
        )
        if record is None or record.revoked_at is not None:
            return None

        if record.expires_at is not None:
            expires_at = record.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if expires_at <= datetime.now(timezone.utc):
                return None

        user = await session.get(User, record.user_id)
        if user is None:
            return None

        record.last_used_at = datetime.now(timezone.utc)
        session.expunge(user)
        return user


class TwiggyTokenVerifier(TokenVerifier):
    """Resolves an opaque bearer token to a Twiggy user."""

    async def verify_token(self, token: str) -> AccessToken | None:
        user = await resolve_token(token)
        if user is None:
            return None
        return AccessToken(
            token=token,
            client_id=user.id,
            scopes=[TWIGGY_SCOPE],
            subject=user.id,
            resource=settings.public_base_url.rstrip("/") + "/mcp",
        )


def current_user_id() -> str | None:
    """The authenticated caller for the request in flight.

    Imported lazily so this module stays importable in contexts where no MCP
    request is active (tests, the seeding CLI).
    """
    from mcp.server.auth.middleware.auth_context import get_access_token

    access = get_access_token()
    if access is None:
        return None
    return access.subject or access.client_id
