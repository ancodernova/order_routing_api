"""Smoke tests for Phase 1 application setup and health endpoint."""

from fastapi.testclient import TestClient

from app.config import (
    AVERAGE_SPEED_KMH,
    DEFAULT_SETTINGS,
    DEPOT_COORDINATES,
    EARTH_RADIUS_KM,
    HANDLING_HOURS,
    HEAVY_GVW_THRESHOLD_KG,
    MAX_DAILY_DRIVING_HOURS,
    MAX_PICKUP_DISTANCE_KM,
)
from app.main import create_app


def test_health_endpoint_returns_ok() -> None:
    """GET /health returns 200 with service status payload."""
    client = TestClient(create_app())
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "Order Routing API",
        "version": "0.1.0",
    }


def test_config_constants_match_specification() -> None:
    """Domain constants and starter CSV paths align with the assignment spec."""
    assert EARTH_RADIUS_KM == 6371.0
    assert MAX_DAILY_DRIVING_HOURS == 9.0
    assert MAX_PICKUP_DISTANCE_KM == 100.0
    assert AVERAGE_SPEED_KMH == 40.0
    assert HANDLING_HOURS == 0.5
    assert HEAVY_GVW_THRESHOLD_KG == 7500
    assert set(DEPOT_COORDINATES.keys()) == {"DEL", "BOM", "BLR", "HYD"}
    assert DEFAULT_SETTINGS.drivers_csv_path.is_file()
    assert DEFAULT_SETTINGS.trucks_csv_path.is_file()
