"""Unit tests for haversine distance and trip estimation utilities."""

import pytest

from app.config import DEPOT_COORDINATES
from app.geo import depot_distance_km, estimate_trip, haversine_km
from app.models import Depot


def test_haversine_zero_for_identical_coordinates() -> None:
    """Distance from a point to itself is zero."""
    lat, lon = DEPOT_COORDINATES["DEL"]
    assert haversine_km(lat, lon, lat, lon) == 0.0


def test_haversine_antipodal_points_does_not_fail() -> None:
    """Antipodal coordinates safely return half Earth circumference (~pi * R)."""
    distance = haversine_km(0.0, 0.0, 0.0, 180.0)
    assert distance == pytest.approx(3.141592653589793 * 6371.0, rel=1e-6)


def test_haversine_matches_expected_intercity_distances() -> None:
    """Check known Indian city distances including sample order O0029 (~1,250 km)."""
    del_to_bom = haversine_km(*DEPOT_COORDINATES["DEL"], *DEPOT_COORDINATES["BOM"])
    assert 1140.0 < del_to_bom < 1160.0

    # O0029 in data/orders.csv: HYD pickup to DEL drop
    hyd_to_del_o0029 = haversine_km(17.39, 78.49, 28.61, 77.21)
    assert 1240.0 < hyd_to_del_o0029 < 1265.0


def test_depot_distance_and_estimate_trip_formula() -> None:
    """Trip estimate equals (depot->pickup + pickup->drop) / 40 + 0.5 handling."""
    pickup_lat, pickup_lon = 28.6139, 77.2090  # DEL depot itself -> 0 km pickup leg
    drop_lat, drop_lon = 28.7041, 77.1025

    assert depot_distance_km(Depot.DEL, pickup_lat, pickup_lon) == 0.0
    leg2 = haversine_km(pickup_lat, pickup_lon, drop_lat, drop_lon)
    estimate = estimate_trip(Depot.DEL, pickup_lat, pickup_lon, drop_lat, drop_lon)

    assert estimate.depot_to_pickup_km == 0.0
    assert estimate.pickup_to_drop_km == pytest.approx(leg2)
    assert estimate.total_distance_km == pytest.approx(leg2)
    assert estimate.estimated_hours == pytest.approx(leg2 / 40.0 + 0.5)


def test_depot_distance_rejects_unknown_depot() -> None:
    """Unknown depot code raises ValueError."""
    with pytest.raises(ValueError, match="Unknown depot code"):
        depot_distance_km("CCU", 22.5726, 88.3639)
