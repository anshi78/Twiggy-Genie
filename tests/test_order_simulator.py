"""Tests for the time-derived order simulator.

No sleeping, no background workers, no flakiness: the simulator takes `now` as
an argument, so every transition is asserted by moving a fake clock.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services.orders import (
    LIFECYCLE,
    REAL_TIME,
    OrderStatus,
    derive_status,
    estimated_delivery_at,
    milestones,
)

T0 = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
PREP = 20
ETA = 45


def at(minutes: float) -> datetime:
    """Wall clock `minutes` of simulated time after T0 (speed is 1.0 in tests)."""
    return T0 + timedelta(minutes=minutes)


def snap_at(minutes: float, **kwargs):
    """Simulator state `minutes` of simulated time in, pinned to real speed."""
    return derive_status(
        placed_at=T0,
        prep_minutes=PREP,
        eta_minutes=ETA,
        now=at(minutes),
        seconds_per_minute=REAL_TIME,
        **kwargs,
    )


def status_at(minutes: float, **kwargs) -> OrderStatus:
    return snap_at(minutes, **kwargs).status


# ------------------------------------------------------------- progression


@pytest.mark.parametrize(
    ("minutes", "expected"),
    [
        (0, OrderStatus.PLACED),
        (0.5, OrderStatus.PLACED),
        (2, OrderStatus.ACCEPTED),
        (3, OrderStatus.ACCEPTED),
        (4, OrderStatus.PREPARING),
        (19, OrderStatus.PREPARING),
        (20, OrderStatus.OUT_FOR_DELIVERY),
        (44, OrderStatus.OUT_FOR_DELIVERY),
        (45, OrderStatus.DELIVERED),
        (500, OrderStatus.DELIVERED),
    ],
)
def test_status_progresses_with_elapsed_time(minutes, expected):
    assert status_at(minutes) is expected


def test_kitchen_hands_over_exactly_at_prep_minutes():
    """OUT_FOR_DELIVERY must begin when cooking ends, not at a made-up fraction."""
    assert status_at(PREP - 0.1) is OrderStatus.PREPARING
    assert status_at(PREP) is OrderStatus.OUT_FOR_DELIVERY


def test_delivered_exactly_at_eta():
    assert status_at(ETA - 0.1) is OrderStatus.OUT_FOR_DELIVERY
    assert status_at(ETA) is OrderStatus.DELIVERED


def test_status_never_moves_backwards():
    seen = []
    for minute in range(0, ETA + 10):
        seen.append(status_at(minute))
    indices = [LIFECYCLE.index(s) for s in seen]
    assert indices == sorted(indices), "lifecycle must be monotonic"


def test_simulator_is_deterministic():
    """Same inputs, same answer -- otherwise evals measure noise."""
    first = snap_at(12)
    second = snap_at(12)
    assert first == second


# ------------------------------------------------------------ cancellation


@pytest.mark.parametrize("minutes", [0, 2, 10, 19.9])
def test_cancellable_before_the_rider_collects(minutes):
    snap = snap_at(minutes)
    assert snap.can_cancel is True


@pytest.mark.parametrize("minutes", [20, 30, 45, 60])
def test_not_cancellable_once_out_for_delivery(minutes):
    snap = snap_at(minutes)
    assert snap.can_cancel is False


def test_cancelled_order_reports_cancelled_regardless_of_clock():
    snap = snap_at(999, cancelled_at=at(5))
    assert snap.status is OrderStatus.CANCELLED
    assert snap.can_cancel is False
    assert snap.remaining_minutes == 0


# ----------------------------------------------------------------- details


def test_remaining_minutes_counts_down_and_floors_at_zero():
    assert snap_at(0).remaining_minutes == ETA
    assert snap_at(30).remaining_minutes == 15
    assert snap_at(999).remaining_minutes == 0


def test_progress_is_bounded():
    for minute in (0, 10, 44, 45, 1000):
        snap = snap_at(minute)
        assert 0.0 <= snap.progress <= 1.0


def test_next_status_is_reported_until_delivery():
    snap = snap_at(5)
    assert snap.next_status is OrderStatus.OUT_FOR_DELIVERY
    assert snap.next_status_in_minutes == 15

    done = snap_at(100)
    assert done.next_status is None
    assert done.next_status_in_minutes is None


def test_milestones_stay_ordered_even_for_degenerate_inputs():
    """A 1-minute prep with a 1-minute ETA must not invert the lifecycle."""
    marks = milestones(prep_minutes=1, eta_minutes=1)
    values = [marks[s] for s in LIFECYCLE]
    assert values == sorted(values)


def test_estimated_delivery_at_matches_eta_in_real_time():
    assert estimated_delivery_at(
        T0, 45, seconds_per_minute=REAL_TIME
    ) == T0 + timedelta(minutes=45)


def test_simulation_speed_compresses_wall_clock():
    """The 60x default must deliver a 45-minute order in 45 real seconds."""
    assert estimated_delivery_at(
        T0, 45, seconds_per_minute=1.0
    ) == T0 + timedelta(seconds=45)
