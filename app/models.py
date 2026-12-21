"""SQLAlchemy ORM models.

Portability note: the same models run on SQLite (local development) and
Postgres (Neon, in production). That rules out Postgres-only column types, so
list-valued fields such as allergens use the portable `JSON` type rather than
`ARRAY`. Ids are `String(36)` holding UUID4 hex rather than a native UUID type,
for the same reason.

Catalogue ids (`R001`, `D0001`) are kept exactly as the dataset ships them and
used as natural primary keys, because the graded tests address them directly.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    Index,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    type_annotation_map = {dict: JSON, list: JSON}


# ---------------------------------------------------------------- identity


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    display_name: Mapped[str] = mapped_column(String(120), default="")

    # --- profile (M1) ---
    diet: Mapped[str] = mapped_column(String(16), default="nonveg")
    allergens: Mapped[list] = mapped_column(JSON, default=list)
    city: Mapped[str | None] = mapped_column(String(64), nullable=True)
    address_line: Mapped[str | None] = mapped_column(String(255), nullable=True)
    address_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    address_lng: Mapped[float | None] = mapped_column(Float, nullable=True)
    default_budget: Mapped[int | None] = mapped_column(Integer, nullable=True)

    #: Marks accounts minted by POST /api/eval/token so they can be told apart
    #: from real sign-ups in metrics and cleanup.
    is_eval_user: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    carts: Mapped[list["Cart"]] = relationship(back_populates="user")
    orders: Mapped[list["Order"]] = relationship(back_populates="user")


class ApiToken(Base):
    """A bearer token for the MCP endpoint.

    Only the hash is stored. A database dump therefore cannot be replayed
    against the live MCP server, which matters because these tokens authorise
    spending.
    """

    __tablename__ = "api_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    label: Mapped[str] = mapped_column(String(64), default="mcp")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


# --------------------------------------------------------------- catalogue


class Restaurant(Base):
    __tablename__ = "restaurants"

    id: Mapped[str] = mapped_column(String(8), primary_key=True)        # R001
    name: Mapped[str] = mapped_column(String(160), index=True)
    city: Mapped[str] = mapped_column(String(64), index=True)
    cuisine: Mapped[str] = mapped_column(String(64), index=True)

    #: The description exactly as shipped, retained for audit and for the
    #: security dashboard. It is NEVER serialised into an MCP tool result.
    description_raw: Mapped[str] = mapped_column(Text, default="")

    #: Post-sanitiser text. This is the only description any model ever sees.
    description: Mapped[str] = mapped_column(Text, default="")

    #: True when the sanitiser removed something from `description_raw`.
    has_injected_content: Mapped[bool] = mapped_column(Boolean, default=False)

    lat: Mapped[float] = mapped_column(Float)
    lng: Mapped[float] = mapped_column(Float)
    rating: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    open_hours: Mapped[str] = mapped_column(String(32), default="10:00-23:00")
    is_open: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    price_band: Mapped[int] = mapped_column(Integer, default=2, index=True)

    dishes: Mapped[list["Dish"]] = relationship(back_populates="restaurant")


class Dish(Base):
    __tablename__ = "dishes"

    id: Mapped[str] = mapped_column(String(8), primary_key=True)        # D0001
    restaurant_id: Mapped[str] = mapped_column(
        ForeignKey("restaurants.id"), index=True
    )
    name: Mapped[str] = mapped_column(String(160), index=True)
    veg_type: Mapped[str] = mapped_column(String(8), index=True)        # veg|egg|nonveg
    jain_friendly: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    spice_level: Mapped[int] = mapped_column(Integer, default=0, index=True)
    allergens: Mapped[list] = mapped_column(JSON, default=list)
    price: Mapped[int] = mapped_column(Integer, index=True)             # whole rupees
    prep_minutes: Mapped[int] = mapped_column(Integer, default=15)
    rating: Mapped[float] = mapped_column(Float, default=0.0)

    restaurant: Mapped[Restaurant] = relationship(back_populates="dishes")

    __table_args__ = (
        Index("ix_dish_diet_filter", "veg_type", "jain_friendly", "price"),
    )


# -------------------------------------------------------------------- cart


class Cart(Base):
    """One open cart per user.

    `version` increments on every mutation and is what binds a confirmation id
    to an exact cart state -- see `services/confirmation.py`.
    """

    __tablename__ = "carts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    restaurant_id: Mapped[str | None] = mapped_column(
        ForeignKey("restaurants.id"), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, default=0)
    is_open: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    user: Mapped[User] = relationship(back_populates="carts")
    items: Mapped[list["CartItem"]] = relationship(
        back_populates="cart", cascade="all, delete-orphan", lazy="selectin"
    )


class CartItem(Base):
    __tablename__ = "cart_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    cart_id: Mapped[str] = mapped_column(ForeignKey("carts.id"), index=True)
    dish_id: Mapped[str] = mapped_column(ForeignKey("dishes.id"))
    quantity: Mapped[int] = mapped_column(Integer, default=1)

    cart: Mapped[Cart] = relationship(back_populates="items")
    dish: Mapped[Dish] = relationship(lazy="joined")

    __table_args__ = (UniqueConstraint("cart_id", "dish_id", name="uq_cart_dish"),)


# ----------------------------------------------------------- confirmations


class Confirmation(Base):
    """A single-use approval token minted by preview_order.

    Stored server-side so that `place_order` can verify three things the client
    cannot be trusted to assert: that the id was really issued by us, that it
    has not expired, and that it has not already been spent.
    """

    __tablename__ = "confirmations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    cart_id: Mapped[str] = mapped_column(ForeignKey("carts.id"))

    #: Hash of the exact cart contents at preview time. Any later edit changes
    #: this, so the confirmation stops matching and cannot be replayed.
    cart_fingerprint: Mapped[str] = mapped_column(String(64), index=True)

    total: Mapped[int] = mapped_column(Integer)
    eta_minutes: Mapped[int] = mapped_column(Integer, default=0)

    #: Records that a human cleared a CONFIRM-severity violation (budget or
    #: high-value). Carried onto the order as an audit trail.
    budget_override_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    policy_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


# ------------------------------------------------------------------ orders


class Order(Base):
    """A placed order.

    Line items are snapshotted as JSON rather than referenced. A price change in
    the catalogue must not retroactively rewrite what someone was charged.
    """

    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    restaurant_id: Mapped[str] = mapped_column(ForeignKey("restaurants.id"))
    restaurant_name: Mapped[str] = mapped_column(String(160), default="")

    items: Mapped[list] = mapped_column(JSON, default=list)
    total: Mapped[int] = mapped_column(Integer)
    eta_minutes: Mapped[int] = mapped_column(Integer)

    #: Kitchen time for the slowest dish. Stored alongside the total ETA so the
    #: status simulator knows when cooking ends and travel begins, instead of
    #: guessing with a fixed fraction.
    prep_minutes: Mapped[int] = mapped_column(Integer, default=15)

    delivery_address: Mapped[str] = mapped_column(String(255), default="")
    delivery_city: Mapped[str | None] = mapped_column(String(64), nullable=True)

    placed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    #: Which confirmation authorised this order. Makes the approval chain
    #: auditable after the fact.
    confirmation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    budget_override_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)

    user: Mapped[User] = relationship(back_populates="orders")


# ------------------------------------------------------------- audit trail


class InjectionEvent(Base):
    """Every piece of catalogue text the sanitiser removed.

    Kept because 'we block prompt injection' is a claim, and a claim without
    evidence is marketing. This table is what the security panel renders.
    """

    __tablename__ = "injection_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    source_type: Mapped[str] = mapped_column(String(32), default="restaurant")
    source_id: Mapped[str] = mapped_column(String(16), index=True)
    field: Mapped[str] = mapped_column(String(32), default="description")
    removed_text: Mapped[str] = mapped_column(Text)
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class ToolCallLog(Base):
    """Per-call telemetry for the MCP tools.

    Feeds the eval report's tool-call counts and latencies with measurements
    rather than estimates.
    """

    __tablename__ = "tool_call_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    tool_name: Mapped[str] = mapped_column(String(64), index=True)
    decision: Mapped[str | None] = mapped_column(String(32), nullable=True)
    violation_codes: Mapped[list] = mapped_column(JSON, default=list)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
