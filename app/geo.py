"""Distance and delivery-ETA model.

M2 defines delivery ETA as `prep_minutes + travel time from the restaurant to
the user's address`. This module is the whole of that calculation.

Two properties matter more than realism here:

  * **Determinism.** No randomness, no wall-clock input. The same restaurant and
    the same address always yield the same ETA, so an eval run is reproducible
    and a regression is a real regression rather than noise.
  * **Purity.** No I/O, so it unit-tests in microseconds.

The model is a straight-line (haversine) distance scaled by a road-winding
factor, divided by an average city speed, plus a flat dispatch buffer for the
rider reaching the counter and handing over. It is a deliberate simplification:
we have coordinates and nothing else -- no road graph, no traffic feed -- and
inventing precision we cannot support would be dishonest rather than clever.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

#: Mean city delivery speed on a two-wheeler, km/h.
AVG_SPEED_KMPH = 22.0

#: Straight-line distance understates road distance. Typical Indian urban grids
#: run roughly 1.3x the crow-flight distance.
ROAD_WINDING_FACTOR = 1.3

#: Flat minutes for the rider to reach the counter and hand the order over.
DISPATCH_BUFFER_MINUTES = 4

#: Fallback coordinates per supported city, computed as the mean position of
#: that city's restaurants in the seed catalogue. Used when a user has given a
#: city but no precise address -- which is every user created through the eval
#: token endpoint, since its profile carries a city and nothing finer.
CITY_CENTROIDS: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.96801, 77.58710),
    "Chennai": (13.06893, 80.27467),
    "Delhi": (28.62248, 77.21457),
    "Hyderabad": (17.38923, 78.48036),
    "Mumbai": (19.05897, 72.87822),
    "Pune": (18.51159, 73.87447),
}

EARTH_RADIUS_KM = 6371.0


@dataclass(frozen=True, slots=True)
class Point:
    lat: float
    lng: float


def haversine_km(a: Point, b: Point) -> float:
    """Great-circle distance between two coordinates, in kilometres."""
    lat1, lat2 = math.radians(a.lat), math.radians(b.lat)
    d_lat = math.radians(b.lat - a.lat)
    d_lng = math.radians(b.lng - a.lng)
    h = (
        math.sin(d_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(d_lng / 2) ** 2
    )
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(h))


def travel_minutes(origin: Point, destination: Point) -> int:
    """Minutes for a rider to go from `origin` to `destination`.

    Rounded up: an ETA that is optimistic by a minute is worse than one that is
    pessimistic by a minute, because the user experiences the first as lateness.
    """
    road_km = haversine_km(origin, destination) * ROAD_WINDING_FACTOR
    minutes = (road_km / AVG_SPEED_KMPH) * 60.0 + DISPATCH_BUFFER_MINUTES
    return math.ceil(minutes)


def delivery_eta_minutes(
    prep_minutes: int, restaurant: Point, destination: Point
) -> int:
    """Total ETA: kitchen time plus travel time.

    Prep and travel are summed rather than overlapped. A rider is dispatched
    towards the end of cooking in reality, but modelling that needs a dispatch
    policy we do not have, and overlapping would make every ETA optimistic.
    """
    return int(prep_minutes) + travel_minutes(restaurant, destination)


def cart_eta_minutes(
    prep_minutes_per_dish: list[int], restaurant: Point, destination: Point
) -> int:
    """ETA for a multi-dish cart.

    The kitchen cooks dishes in parallel, so the order is ready when its
    *slowest* dish is ready -- max, not sum. Summing would make a four-dish
    order look like a two-hour wait.
    """
    if not prep_minutes_per_dish:
        return travel_minutes(restaurant, destination)
    return delivery_eta_minutes(
        max(prep_minutes_per_dish), restaurant, destination
    )


def resolve_destination(
    city: str | None, lat: float | None = None, lng: float | None = None
) -> Point:
    """Best available delivery point for a user.

    Precise coordinates win; otherwise fall back to the city centroid; otherwise
    to Bengaluru, so an ETA is always computable rather than raising mid-order.
    """
    if lat is not None and lng is not None:
        return Point(lat, lng)
    if city and city in CITY_CENTROIDS:
        return Point(*CITY_CENTROIDS[city])
    return Point(*CITY_CENTROIDS["Bengaluru"])
