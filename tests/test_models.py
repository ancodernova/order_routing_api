"""Unit tests for domain models and request input validation."""

import math

from pydantic import ValidationError
import pytest

from app.models import (
    Depot,
    Driver,
    LicenceClass,
    OrderRequest,
    Priority,
    Truck,
    TruckStatus,
    TruckType,
)


def _valid_order_payload() -> dict:
    return {
        "order_id": "  O1001  ",
        "customer": "  Customer 01  ",
        "pickup_lat": 28.6139,
        "pickup_lon": 77.2090,
        "drop_lat": 28.7041,
        "drop_lon": 77.1025,
        "weight_kg": 500,
        "volume_m3": 2.5,
        "temp_controlled": False,
        "hazmat": False,
        "priority": "standard",
    }


def test_order_request_valid_and_strips_whitespace() -> None:
    """Valid order payloads succeed and trim outer whitespace on string IDs."""
    order = OrderRequest(**_valid_order_payload())
    assert order.order_id == "O1001"
    assert order.customer == "Customer 01"
    assert order.weight_kg == 500.0
    assert order.priority is Priority.STANDARD


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("order_id", "   "),
        ("customer", ""),
        ("weight_kg", 0),
        ("weight_kg", -10.0),
        ("weight_kg", True),
        ("weight_kg", math.nan),
        ("weight_kg", math.inf),
        ("volume_m3", 0.0),
        ("volume_m3", -1.5),
        ("pickup_lat", 90.1),
        ("pickup_lat", -90.1),
        ("pickup_lat", math.nan),
        ("pickup_lon", 180.1),
        ("pickup_lon", -180.1),
        ("drop_lat", -95.0),
        ("drop_lon", 200.0),
        ("priority", "urgent"),
        ("temp_controlled", "true"),
        ("temp_controlled", 1),
        ("hazmat", "yes"),
    ],
)
def test_order_request_rejects_bad_inputs(field: str, bad_value: object) -> None:
    """Invalid field values raise Pydantic ValidationError."""
    payload = _valid_order_payload()
    payload[field] = bad_value
    with pytest.raises(ValidationError):
        OrderRequest(**payload)


def test_order_request_rejects_missing_required_field() -> None:
    """Missing required fields raise Pydantic ValidationError."""
    payload = _valid_order_payload()
    del payload["drop_lon"]
    with pytest.raises(ValidationError):
        OrderRequest(**payload)


def test_driver_and_truck_availability_properties() -> None:
    """Driver and truck availability reflects duty/maintenance status and assignment."""
    driver = Driver(
        driver_id="D901",
        name="Test Driver",
        licence_class=LicenceClass.LMV,
        hazmat_certified=False,
        depot=Depot.DEL,
        hours_driven_today=2.0,
        on_duty=True,
        rating=4.5,
    )
    assert driver.is_available is True
    assert driver.model_copy(update={"assigned_order_id": "O1"}).is_available is False
    assert driver.model_copy(update={"on_duty": False}).is_available is False

    truck = Truck(
        truck_id="T901",
        type=TruckType.MINI,
        capacity_kg=750,
        capacity_m3=4.0,
        gvw_kg=1800,
        refrigerated=False,
        hazmat_approved=False,
        depot=Depot.DEL,
        status=TruckStatus.AVAILABLE,
    )
    assert truck.is_available is True
    assert truck.model_copy(update={"assigned_order_id": "O1"}).is_available is False
    assert truck.model_copy(update={"status": TruckStatus.MAINTENANCE}).is_available is False
