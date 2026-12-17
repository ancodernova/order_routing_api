"""Haversine distance and trip time estimation utilities."""

from dataclasses import dataclass
import math

from app.config import (
    AVERAGE_SPEED_KMH,
    DEPOT_COORDINATES,
    EARTH_RADIUS_KM,
    HANDLING_HOURS,
)
from app.models import Depot


@dataclass(frozen=True)
class TripEstimate:
    """Estimated distances and duration for an order dispatched from a depot."""

    depot_to_pickup_km: float
    pickup_to_drop_km: float
    total_distance_km: float
    estimated_hours: float


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute straight-line distance in km using Earth radius 6,371 km."""
    lat1_rad = math.radians(lat1)
    lon1_rad = math.radians(lon1)
    lat2_rad = math.radians(lat2)
    lon2_rad = math.radians(lon2)

    dlat = lat2_rad - lat1_rad
    dlon = lon2_rad - lon1_rad

    a = (
        math.sin(dlat / 2.0) ** 2
        + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(dlon / 2.0) ** 2
    )
    # Clamp floating-point rounding drift into [0.0, 1.0] before sqrt/asin.
    a = min(1.0, max(0.0, a))
    central_angle = 2.0 * math.asin(math.sqrt(a))
    return EARTH_RADIUS_KM * central_angle


def get_depot_coordinates(depot: Depot | str) -> tuple[float, float]:
    """Return (lat, lon) coordinates for a depot code."""
    code = depot.value if isinstance(depot, Depot) else depot
    if code not in DEPOT_COORDINATES:
        raise ValueError(f"Unknown depot code: {code!r}")
    return DEPOT_COORDINATES[code]


def depot_distance_km(depot: Depot | str, lat: float, lon: float) -> float:
    """Compute straight-line distance in km from a depot to a coordinate."""
    depot_lat, depot_lon = get_depot_coordinates(depot)
    return haversine_km(depot_lat, depot_lon, lat, lon)


def estimate_trip(
    depot: Depot | str,
    pickup_lat: float,
    pickup_lon: float,
    drop_lat: float,
    drop_lon: float,
) -> TripEstimate:
    """Estimate trip distances and driving+handling hours for a depot-pickup-drop leg."""
    depot_to_pickup_km = depot_distance_km(depot, pickup_lat, pickup_lon)
    pickup_to_drop_km = haversine_km(pickup_lat, pickup_lon, drop_lat, drop_lon)
    total_distance_km = depot_to_pickup_km + pickup_to_drop_km
    estimated_hours = total_distance_km / AVERAGE_SPEED_KMH + HANDLING_HOURS
    return TripEstimate(
        depot_to_pickup_km=depot_to_pickup_km,
        pickup_to_drop_km=pickup_to_drop_km,
        total_distance_km=total_distance_km,
        estimated_hours=estimated_hours,
    )
