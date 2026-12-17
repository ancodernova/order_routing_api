"""Endpoint smoke tests for Phase 4 API routes and fleet state transitions."""

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import DATA_DIR, DEPOT_COORDINATES, Settings
from app.main import create_app


def _make_client(tmp_path: Path) -> TestClient:
    settings = Settings(
        drivers_csv_path=DATA_DIR / "drivers.csv",
        trucks_csv_path=DATA_DIR / "trucks.csv",
        db_path=tmp_path / "test_state.db",
    )
    return TestClient(create_app(settings))


def _del_order(order_id: str, **overrides: object) -> dict:
    lat, lon = DEPOT_COORDINATES["DEL"]
    payload = {
        "order_id": order_id,
        "customer": "Customer 01",
        "pickup_lat": lat + 0.01,
        "pickup_lon": lon + 0.01,
        "drop_lat": lat + 0.05,
        "drop_lon": lon + 0.05,
        "weight_kg": 400.0,
        "volume_m3": 2.0,
        "temp_controlled": False,
        "hazmat": False,
        "priority": "standard",
    }
    payload.update(overrides)
    return payload


def test_fleet_listing_and_available_only_filter(tmp_path: Path) -> None:
    """GET /drivers and GET /trucks support full listing and available_only filter."""
    with _make_client(tmp_path) as client:
        all_drivers = client.get("/drivers").json()
        avail_drivers = client.get("/drivers", params={"available_only": True}).json()
        assert len(all_drivers) == 30
        assert len(avail_drivers) == 28  # D001 and D002 are off duty

        all_trucks = client.get("/trucks").json()
        avail_trucks = client.get("/trucks", params={"available_only": True}).json()
        assert len(all_trucks) == 32
        assert len(avail_trucks) == 30  # T004 and T011 are in maintenance


def test_route_get_cancel_and_complete_lifecycle(tmp_path: Path) -> None:
    """Verify routing, assignment lookup, cancel freeing resources, and complete adding hours."""
    with _make_client(tmp_path) as client:
        # 1. Route order O_CANCEL
        resp = client.post("/orders/route", json=_del_order("O_CANCEL"))
        assert resp.status_code == 200
        body = resp.json()
        assert body["order_id"] == "O_CANCEL"
        assert body["status"] == "assigned"
        assert body["distance_km"] > 0
        assert body["estimated_hours"] >= 0.5
        assert body["reason"]
        driver_id = body["driver"]["driver_id"]
        truck_id = body["truck"]["truck_id"]

        # Verify assignment shows up in GET /assignments and GET /assignments/{order_id}
        assert len(client.get("/assignments").json()) == 1
        fetched = client.get("/assignments/O_CANCEL")
        assert fetched.status_code == 200
        assert fetched.json()["driver_id"] == driver_id

        # Verify driver and truck are marked unavailable
        avail_driver_ids = {
            d["driver_id"] for d in client.get("/drivers?available_only=true").json()
        }
        avail_truck_ids = {
            t["truck_id"] for t in client.get("/trucks?available_only=true").json()
        }
        assert driver_id not in avail_driver_ids
        assert truck_id not in avail_truck_ids

        # 2. Cancel O_CANCEL and confirm driver + truck are freed
        cancelled = client.delete("/assignments/O_CANCEL")
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"

        avail_driver_ids = {
            d["driver_id"] for d in client.get("/drivers?available_only=true").json()
        }
        avail_truck_ids = {
            t["truck_id"] for t in client.get("/trucks?available_only=true").json()
        }
        assert driver_id in avail_driver_ids
        assert truck_id in avail_truck_ids

        # 3. Route O_DONE and complete it; verify hours added and resources freed
        done_route = client.post("/orders/route", json=_del_order("O_DONE"))
        assert done_route.status_code == 200
        done_body = done_route.json()
        d_id = done_body["driver"]["driver_id"]
        hours_before = done_body["driver"]["hours_driven_today"]
        est_hours = done_body["estimated_hours"]

        completed = client.post("/assignments/O_DONE/complete")
        assert completed.status_code == 200
        assert completed.json()["status"] == "completed"

        drivers_by_id = {d["driver_id"]: d for d in client.get("/drivers").json()}
        assert drivers_by_id[d_id]["available"] is True
        assert drivers_by_id[d_id]["hours_driven_today"] == round(
            hours_before + est_hours, 2
        )


def test_unroutable_and_batch_endpoints(tmp_path: Path) -> None:
    """Unroutable order returns 422 with blocking rules; batch supports object and list payloads."""
    with _make_client(tmp_path) as client:
        too_heavy = client.post(
            "/orders/route",
            json=_del_order("O_HEAVY", weight_kg=9000.0, volume_m3=30.0),
        )
        assert too_heavy.status_code == 422
        err_body = too_heavy.json()
        assert err_body["status"] == "unroutable"
        assert any(r["rule"] == "rule_2_capacity" for r in err_body["blocking_reasons"])

        # Object payload {"orders": [...]} with express prioritized before standard
        batch_obj = client.post(
            "/orders/route-batch",
            json={
                "orders": [
                    _del_order("B_STD", priority="standard"),
                    _del_order("B_EXP", priority="express"),
                ]
            },
        )
        assert batch_obj.status_code == 200
        batch_data = batch_obj.json()
        assert batch_data["assigned_count"] == 2
        assert batch_data["processing_order"] == ["B_EXP", "B_STD"]
        assert [r["order_id"] for r in batch_data["results"]] == ["B_STD", "B_EXP"]

        # Raw list payload [...] also works
        batch_list = client.post(
            "/orders/route-batch",
            json=[_del_order("B_LIST")],
        )
        assert batch_list.status_code == 200
        assert batch_list.json()["assigned_count"] == 1
