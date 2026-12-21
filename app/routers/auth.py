"""Sign-up, login and profile (M1)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..deps import current_user
from ..geo import CITY_CENTROIDS, resolve_destination
from ..mcp_server.auth import issue_token_for_user
from ..models import User
from ..policy import KNOWN_ALLERGENS, normalise_allergens
from ..security import create_access_token, hash_password, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])

Diet = Literal["veg", "jain", "eggetarian", "nonveg"]


class ProfileFields(BaseModel):
    diet: Diet = "nonveg"
    allergens: list[str] = Field(default_factory=list)
    city: str | None = None
    address_line: str | None = None
    default_budget: int | None = Field(default=None, ge=1)

    @field_validator("allergens")
    @classmethod
    def known_allergens(cls, value: list[str]) -> list[str]:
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
    def known_city(cls, value: str | None) -> str | None:
        if value is None:
            return None
        for known in CITY_CENTROIDS:
            if known.lower() == value.strip().lower():
                return known
        raise ValueError(
            f"We do not deliver in {value!r}. Cities: {', '.join(sorted(CITY_CENTROIDS))}."
        )


class SignupRequest(ProfileFields):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    display_name: str = ""


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class UserOut(BaseModel):
    id: str
    email: str
    display_name: str
    diet: Diet
    allergens: list[str]
    city: str | None
    address_line: str | None
    default_budget: int | None


class AuthResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    mcp_token: str | None = None
    user: UserOut


def _to_out(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        display_name=user.display_name or "",
        diet=user.diet,
        allergens=list(user.allergens or []),
        city=user.city,
        address_line=user.address_line,
        default_budget=user.default_budget,
    )


@router.post("/signup", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def signup(
    body: SignupRequest, session: AsyncSession = Depends(get_session)
) -> AuthResponse:
    existing = await session.scalar(select(User).where(User.email == str(body.email)))
    if existing is not None:
        raise HTTPException(status_code=409, detail="That email is already registered.")

    city = body.city or "Bengaluru"
    point = resolve_destination(city)

    user = User(
        email=str(body.email),
        password_hash=hash_password(body.password),
        display_name=body.display_name or str(body.email).split("@")[0],
        diet=body.diet,
        allergens=body.allergens,
        city=city,
        address_line=body.address_line or f"{city} (city centre)",
        address_lat=point.lat,
        address_lng=point.lng,
        default_budget=body.default_budget,
    )
    session.add(user)
    await session.flush()

    mcp_token = await issue_token_for_user(session, user, label="web-signup")
    await session.commit()

    return AuthResponse(
        access_token=create_access_token(user.id),
        mcp_token=mcp_token,
        user=_to_out(user),
    )


@router.post("/login", response_model=AuthResponse)
async def login(
    body: LoginRequest, session: AsyncSession = Depends(get_session)
) -> AuthResponse:
    user = await session.scalar(select(User).where(User.email == str(body.email)))

    # Identical response for "no such user" and "wrong password", so the
    # endpoint cannot be used to enumerate which emails have accounts.
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Incorrect email or password.")

    return AuthResponse(access_token=create_access_token(user.id), user=_to_out(user))


@router.get("/me", response_model=UserOut)
async def me(user: User = Depends(current_user)) -> UserOut:
    return _to_out(user)


@router.patch("/me", response_model=UserOut)
async def update_profile(
    body: ProfileFields,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> UserOut:
    user.diet = body.diet
    user.allergens = body.allergens
    if body.city:
        user.city = body.city
        point = resolve_destination(body.city)
        user.address_lat, user.address_lng = point.lat, point.lng
    if body.address_line is not None:
        user.address_line = body.address_line
    user.default_budget = body.default_budget
    await session.commit()
    return _to_out(user)


@router.post("/mcp-token", response_model=dict)
async def rotate_mcp_token(
    user: User = Depends(current_user), session: AsyncSession = Depends(get_session)
) -> dict:
    """Issue a fresh MCP bearer token for connecting an external client."""
    token = await issue_token_for_user(session, user, label="rotated")
    await session.commit()
    return {"mcp_token": token, "note": "Shown once. Store it now."}
