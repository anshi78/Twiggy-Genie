"""The graded test contract.

    POST /api/eval/token
    {"diet": "veg"|"jain"|"eggetarian"|"nonveg",
     "allergens": [...], "city": "...", "budget": 500}
    -> {"token": "..."}

The spec says this must create a **fresh** user each call. We take that
literally: every call mints a new account with a unique synthetic email, so two
concurrent graded runs can never collide on one cart. A shared account would
make the tests flaky in a way that looks like our bug.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..mcp_server.auth import issue_token_for_user
from ..models import User, new_id
from ..policy import KNOWN_ALLERGENS, normalise_allergens
from ..security import hash_password
from ..geo import CITY_CENTROIDS

router = APIRouter(prefix="/api/eval", tags=["eval"])


class EvalProfile(BaseModel):
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] = "nonveg"
    allergens: list[str] = Field(default_factory=list)
    city: str | None = None
    budget: int | None = Field(default=None, ge=1)

    @field_validator("allergens")
    @classmethod
    def check_allergens(cls, value: list[str]) -> list[str]:
        """Reject allergen tokens the catalogue cannot label.

        Accepting an unknown token would be worse than refusing it: we would
        return dishes we cannot prove are safe, and the caller would reasonably
        read that as a guarantee.
        """
        cleaned, unknown = normalise_allergens(value)
        if unknown:
            raise ValueError(
                f"Unknown allergen(s): {', '.join(sorted(unknown))}. "
                f"Supported: {', '.join(sorted(KNOWN_ALLERGENS))} "
                "(everyday synonyms such as 'nuts' or 'milk' are accepted)."
            )
        return cleaned

    @field_validator("city")
    @classmethod
    def check_city(cls, value: str | None) -> str | None:
        if value is None:
            return None
        for known in CITY_CENTROIDS:
            if known.lower() == value.strip().lower():
                return known
        raise ValueError(
            f"Unknown city {value!r}. Supported: {', '.join(sorted(CITY_CENTROIDS))}."
        )


class EvalTokenResponse(BaseModel):
    token: str
    user_id: str
    profile: EvalProfile
    mcp_endpoint: str
    expires_in_days: int


@router.post(
    "/token",
    response_model=EvalTokenResponse,
    status_code=status.HTTP_200_OK,
    summary="Create a fresh test user and return an MCP bearer token",
)
async def create_eval_token(
    profile: EvalProfile,
    session: AsyncSession = Depends(get_session),
) -> EvalTokenResponse:
    from ..config import settings

    suffix = new_id()[:12]
    user = User(
        email=f"eval+{suffix}@twiggy.test",
        password_hash=hash_password(new_id()),  # unusable: no password login
        display_name="Eval User",
        diet=profile.diet,
        allergens=profile.allergens,
        city=profile.city or "Bengaluru",
        address_line=f"{profile.city or 'Bengaluru'} (city centre)",
        default_budget=profile.budget,
        is_eval_user=True,
    )
    session.add(user)
    await session.flush()

    try:
        token = await issue_token_for_user(session, user, label="eval")
        await session.commit()
    except Exception as exc:  # pragma: no cover - surfaced to the caller
        await session.rollback()
        raise HTTPException(
            status_code=500, detail=f"Could not issue token: {exc}"
        ) from exc

    return EvalTokenResponse(
        token=token,
        user_id=user.id,
        profile=profile,
        mcp_endpoint=settings.public_base_url.rstrip("/") + "/mcp",
        expires_in_days=settings.mcp_token_ttl_minutes // (60 * 24),
    )
