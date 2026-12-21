"""Order lifecycle and the status simulator.

M2 requires PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED,
"driven by a simulator".

The obvious implementation is a background task that wakes up and advances
rows. We deliberately do not do that, because the deployment target is Vercel's
Python runtime, where a function may be frozen the instant it returns its
response. A background thread there is not slow or unreliable -- it simply does
not run, and the bug shows up as orders eternally stuck in PLACED on
production while working perfectly on a developer's laptop.

Instead, status is a **pure function of elapsed time**:

    status = f(placed_at, prep_minutes, eta_minutes, cancelled_at, now)

This is strictly better here, not merely a workaround:

  * Correct on any host -- serverless, container, or a laptop that slept.
  * No drift. There is no persisted status that can disagree with the clock,
    and therefore no reconciliation job.
  * Trivially testable: pass a fake `now` and assert. No sleeping in tests.
  * Reproducible evals, because the same inputs always give the same answer.

The cost, stated honestly: the server cannot *push* a transition, since nothing
is running between requests. Live tracking is therefore poll-based (the SSE
endpoint recomputes on a short interval). For a delivery ETA measured in tens
of minutes that is indistinguishable to a user, and it buys correctness
everywhere.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from ..config import settings


class OrderStatus(str, Enum):
    PLACED = "PLACED"
    ACCEPTED = "ACCEPTED"
    PREPARING = "PREPARING"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"


#: Statuses after which the rider already holds the food, so cancelling is no
#: longer something the app may do unilaterally.
NON_CANCELLABLE = frozenset({OrderStatus.OUT_FOR_DELIVERY, OrderStatus.DELIVERED, OrderStatus.CANCELLED})

#: Wall-clock seconds in one real minute. Passing this as `seconds_per_minute`
#: runs the simulation at true speed.
REAL_TIME = 60.0

#: The forward-only lifecycle, in order.
LIFECYCLE: tuple[OrderStatus, ...] = (
    OrderStatus.PLACED,
    OrderStatus.ACCEPTED,
    OrderStatus.PREPARING,
    OrderStatus.OUT_FOR_DELIVERY,
    OrderStatus.DELIVERED,
)


@dataclass(frozen=True, slots=True)
class StatusSnapshot:
    status: OrderStatus
    elapsed_minutes: float
    remaining_minutes: int
    progress: float                 # 0.0 .. 1.0
    next_status: OrderStatus | None
    next_status_in_minutes: int | None
    can_cancel: bool
    timeline: tuple[tuple[str, int], ...]   # (status, simulated minute it begins)


def _as_utc(value: datetime) -> datetime:
    """SQLite round-trips datetimes without tzinfo; Postgres keeps it."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def milestones(
    prep_minutes: int,
    eta_minutes: int,
    *,
    accept_fraction: float | None = None,
    prepare_fraction: float | None = None,
) -> dict[OrderStatus, float]:
    """Simulated minute at which each status begins.

    Derived from the order's own numbers rather than fixed fractions:
    the kitchen finishes at `prep_minutes`, the rider arrives at `eta_minutes`,
    and acceptance/cooking are short early slices of the kitchen phase.

    The fractions default to configuration but are injectable, so tests pin
    behaviour instead of inheriting whatever the environment happens to say.
    """
    accept_fraction = (
        settings.order_accept_fraction if accept_fraction is None else accept_fraction
    )
    prepare_fraction = (
        settings.order_prepare_fraction if prepare_fraction is None else prepare_fraction
    )

    prep = max(int(prep_minutes), 1)
    eta = max(int(eta_minutes), prep + 1)

    accepted_at = min(prep * accept_fraction, 2.0)
    preparing_at = min(prep * prepare_fraction, 4.0)

    return {
        OrderStatus.PLACED: 0.0,
        OrderStatus.ACCEPTED: round(accepted_at, 3),
        OrderStatus.PREPARING: round(max(preparing_at, accepted_at + 0.1), 3),
        OrderStatus.OUT_FOR_DELIVERY: float(prep),
        OrderStatus.DELIVERED: float(eta),
    }


def elapsed_simulated_minutes(
    placed_at: datetime,
    now: datetime | None = None,
    *,
    seconds_per_minute: float | None = None,
) -> float:
    """Simulated minutes since the order was placed.

    `seconds_per_minute` is how many wall-clock seconds represent one simulated
    minute. Pass `REAL_TIME` (60.0) for true speed; the configured default is
    much smaller so a 45-minute delivery is watchable in a demo.
    """
    now = now or datetime.now(timezone.utc)
    if seconds_per_minute is None:
        seconds_per_minute = settings.simulation_seconds_per_minute
    real_seconds = (now - _as_utc(placed_at)).total_seconds()
    return max(real_seconds / max(seconds_per_minute, 0.001), 0.0)


def derive_status(
    *,
    placed_at: datetime,
    prep_minutes: int,
    eta_minutes: int,
    cancelled_at: datetime | None = None,
    now: datetime | None = None,
    seconds_per_minute: float | None = None,
) -> StatusSnapshot:
    """The whole simulator. Pure: same inputs, same output, always.

    Nothing here reads the wall clock or global state unless the caller omits
    `now` and `seconds_per_minute`, which is what makes the tests exact rather
    than approximate.
    """
    now = now or datetime.now(timezone.utc)
    marks = milestones(prep_minutes, eta_minutes)
    eta = marks[OrderStatus.DELIVERED]

    if cancelled_at is not None:
        elapsed_at_cancel = elapsed_simulated_minutes(
            placed_at, _as_utc(cancelled_at), seconds_per_minute=seconds_per_minute
        )
        return StatusSnapshot(
            status=OrderStatus.CANCELLED,
            elapsed_minutes=round(elapsed_at_cancel, 2),
            remaining_minutes=0,
            progress=0.0,
            next_status=None,
            next_status_in_minutes=None,
            can_cancel=False,
            timeline=tuple((s.value, int(m)) for s, m in marks.items()),
        )

    elapsed = elapsed_simulated_minutes(
        placed_at, now, seconds_per_minute=seconds_per_minute
    )

    current = OrderStatus.PLACED
    for status in LIFECYCLE:
        if elapsed >= marks[status]:
            current = status
        else:
            break

    index = LIFECYCLE.index(current)
    nxt = LIFECYCLE[index + 1] if index + 1 < len(LIFECYCLE) else None
    next_in = max(0, round(marks[nxt] - elapsed)) if nxt else None

    return StatusSnapshot(
        status=current,
        elapsed_minutes=round(elapsed, 2),
        remaining_minutes=max(0, round(eta - elapsed)),
        progress=min(1.0, round(elapsed / eta, 4)) if eta else 1.0,
        next_status=nxt,
        next_status_in_minutes=next_in,
        can_cancel=current not in NON_CANCELLABLE,
        timeline=tuple((s.value, int(m)) for s, m in marks.items()),
    )


def estimated_delivery_at(
    placed_at: datetime,
    eta_minutes: int,
    *,
    seconds_per_minute: float | None = None,
) -> datetime:
    """Wall-clock arrival time, respecting the simulation speed."""
    if seconds_per_minute is None:
        seconds_per_minute = settings.simulation_seconds_per_minute
    return _as_utc(placed_at) + timedelta(seconds=eta_minutes * seconds_per_minute)
