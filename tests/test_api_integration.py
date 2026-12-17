"""Comprehensive API integration tests: idempotency, batch priority, bad input, lifecycle, and CSV dataset."""

from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.config import DATA_DIR, DEPOT_COORDINATES, Settings
from app.data_loader import load_orders_csv
from app.main import create_app


def _client_with_custom_fleet(
    tmp_path: Path,
    drivers_csv: str,
    trucks_csv: str,
) -> TestClient:
    drivers_path = tmp_path / "drivers.csv"
    trucks_path = tmp_path / "trucks.csv"
    drivers_path.write_text(drivers_csv, encoding="utf-8")
    trucks_path.write_text(trucks_csv, encoding="utf-8")
    settings = Settings(
        drivers_csv_path=drivers_path,
        trucks_csv_path=trucks_path,
        db_path=tmp_path / "state.db",
    )
    return TestClient(create_app(settings))


def _sample_client(tmp_path: Path) -> TestClient:
    settings = Settings(
        drivers_csv_path=DATA_DIR / "drivers.csv",
        trucks_csv_path=DATA_DIR / "trucks.csv",
        db_path=tmp_path / "sample_state.db",
    )
    return TestClient(create_app(settings))


def _order_payload(order_id: str, depot: str = "DEL", **overrides: object) -> dict:
    lat, lon = DEPOT_COORDINATES[depot]
    payload = {
        "order_id": order_id,
        "customer": "Customer 01",
        "pickup_lat": lat + 0.01,
        "pickup_lon": lon + 0.01,
        "drop_lat": lat + 0.04,
        "drop_lon": lon + 0.04,
        "weight_kg": 400.0,
        "volume_m3": 2.0,
        "temp_controlled": False,
        "hazmat": False,
        "priority": "standard",
    }
    payload.update(overrides)
    return payload


# ---- Retry & Idempotency ----


def test_retry_same_order_id_is_idempotent_and_conflict_is_409(tmp_path: Path) -> None:
    """Retrying identical POST /orders/route returns existing assignment; altered payload returns 409."""
    with _sample_client(tmp_path) as client:
        order = _order_payload("O_RETRY_1")
        first = client.post("/orders/route", json=order)
        assert first.status_code == 200
        first_data = first.json()
        assert first_data["idempotent_replay"] is False

        # Retry identical payload while assigned
        retry = client.post("/orders/route", json=order)
        assert retry.status_code == 200
        retry_data = retry.json()
        assert retry_data["idempotent_replay"] is True
        assert retry_data["driver"]["driver_id"] == first_data["driver"]["driver_id"]
        assert retry_data["truck"]["truck_id"] == first_data["truck"]["truck_id"]
        assert len(client.get("/assignments").json()) == 1

        # Retry with modified payload -> 409 Conflict
        modified = dict(order, weight_kg=450.0)
        conflict = client.post("/orders/route", json=modified)
        assert conflict.status_code == 409

        # Complete order, then retry identical payload -> still idempotent (no second reservation)
        assert client.post("/assignments/O_RETRY_1/complete").status_code == 200
        after_complete = client.post("/orders/route", json=order)
        assert after_complete.status_code == 200
        assert after_complete.json()["idempotent_replay"] is True
        assert after_complete.json()["status"] == "completed"
        assert len(client.get("/assignments").json()) == 1


def test_cancelled_order_can_be_rerouted(tmp_path: Path) -> None:
    """Cancelling frees resources and allows the same order_id to be routed again."""
    with _sample_client(tmp_path) as client:
        order = _order_payload("O_REROUTE")
        r1 = client.post("/orders/route", json=order)
        assert r1.status_code == 200

        del_res = client.delete("/assignments/O_REROUTE")
        assert del_res.status_code == 200
        assert del_res.json()["status"] == "cancelled"

        r2 = client.post("/orders/route", json=order)
        assert r2.status_code == 200
        assert r2.json()["idempotent_replay"] is False
        assert r2.json()["status"] == "assigned"


# ---- Lifecycle State Errors & Hours Accumulation ----


def test_assignment_error_status_codes_and_status_filtering(tmp_path: Path) -> None:
    """Check 404/409 responses on missing or invalid assignment transitions and ?status= filtering."""
    with _sample_client(tmp_path) as client:
        assert client.get("/assignments/NO_SUCH").status_code == 404
        assert client.delete("/assignments/NO_SUCH").status_code == 404
        assert client.post("/assignments/NO_SUCH/complete").status_code == 404

        assert client.post("/orders/route", json=_order_payload("O_A")).status_code == 200
        assert client.post("/orders/route", json=_order_payload("O_B")).status_code == 200

        assert client.post("/assignments/O_A/complete").status_code == 200
        assert client.post("/assignments/O_A/complete").status_code == 409
        assert client.delete("/assignments/O_A").status_code == 409

        assert client.delete("/assignments/O_B").status_code == 200
        assert client.delete("/assignments/O_B").status_code == 409
        assert client.post("/assignments/O_B/complete").status_code == 409

        assert [a["order_id"] for a in client.get("/assignments?status=completed").json()] == ["O_A"]
        assert [a["order_id"] for a in client.get("/assignments?status=cancelled").json()] == ["O_B"]
        assert client.get("/assignments?status=assigned").json() == []
        assert client.get("/assignments?status=unknown").status_code == 422


def test_completing_trip_accumulates_driver_hours_and_blocks_over_9h(tmp_path: Path) -> None:
    """Hours added upon completion count against the 9h daily driving limit on later orders."""
    drivers_csv = "\n".join(
        [
            "driver_id,name,licence_class,hazmat_certified,depot,hours_driven_today,on_duty,rating",
            "D001,Solo Driver,LMV,false,DEL,8.0,true,4.5",
        ]
    )
    trucks_csv = "\n".join(
        [
            "truck_id,type,capacity_kg,capacity_m3,gvw_kg,refrigerated,hazmat_approved,depot,status",
            "T001,mini,750,4.0,1800,false,false,DEL,available",
        ]
    )
    del_lat, del_lon = DEPOT_COORDINATES["DEL"]
    with _client_with_custom_fleet(tmp_path, drivers_csv, trucks_csv) as client:
        # Trip 1: ~0 km -> 0.5h handling -> 8.0 + 0.5 = 8.5h (valid)
        trip1 = {
            "order_id": "O_TRIP1",
            "customer": "Customer 1",
            "pickup_lat": del_lat,
            "pickup_lon": del_lon,
            "drop_lat": del_lat,
            "drop_lon": del_lon,
            "weight_kg": 100.0,
            "volume_m3": 1.0,
            "temp_controlled": False,
            "hazmat": False,
            "priority": "standard",
        }
        assert client.post("/orders/route", json=trip1).status_code == 200
        assert client.post("/assignments/O_TRIP1/complete").status_code == 200

        # Trip 2: ~10 km -> 0.75h -> 8.5 + 0.75 = 9.25h > 9.0h (blocked by Rule 7)
        trip2 = dict(trip1, order_id="O_TRIP2", drop_lat=del_lat + 0.1)
        blocked = client.post("/orders/route", json=trip2)
        assert blocked.status_code == 422
        assert blocked.json()["blocking_reasons"][0]["rule"] == "rule_7_driving_hours"


# ---- Batch Prioritization & Duplicate Handling ----


def test_batch_prioritizes_express_and_handles_duplicates_and_conflicts(tmp_path: Path) -> None:
    """Batch allocates best driver to express first and handles replay/conflict inside one batch."""
    drivers_csv = "\n".join(
        [
            "driver_id,name,licence_class,hazmat_certified,depot,hours_driven_today,on_duty,rating",
            "D001,Top Driver,LMV,false,DEL,0.0,true,4.9",
            "D002,Second Driver,LMV,false,DEL,0.0,true,3.8",
        ]
    )
    trucks_csv = "\n".join(
        [
            "truck_id,type,capacity_kg,capacity_m3,gvw_kg,refrigerated,hazmat_approved,depot,status",
            "T001,mini,750,4.0,1800,false,false,DEL,available",
            "T002,lcv,2000,12.0,4500,false,false,DEL,available",
        ]
    )
    with _client_with_custom_fleet(tmp_path, drivers_csv, trucks_csv) as client:
        batch = {
            "orders": [
                _order_payload("STD_ORDER", weight_kg=200.0, volume_m3=1.0, priority="standard"),
                _order_payload("EXP_ORDER", weight_kg=200.0, volume_m3=1.0, priority="express"),
                _order_payload("EXP_ORDER", weight_kg=200.0, volume_m3=1.0, priority="express"),
                _order_payload("STD_ORDER", weight_kg=999.0, volume_m3=1.0, priority="standard"),
            ]
        }
        res = client.post("/orders/route-batch", json=batch)
        assert res.status_code == 200
        data = res.json()

        # Processing order runs EXP_ORDER before STD_ORDER, and heavier STD_ORDER (999 kg) before 200 kg
        assert data["processing_order"] == [
            "EXP_ORDER",
            "EXP_ORDER",
            "STD_ORDER",
            "STD_ORDER",
        ]
        assert data["assigned_count"] == 2
        assert data["replayed_count"] == 1
        assert data["conflict_count"] == 1

        # Express got D001 (rating 4.9) + mini T001
        exp_result = data["results"][1]
        assert exp_result["outcome"] == "assigned"
        assert exp_result["assignment"]["driver"]["driver_id"] == "D001"
        assert exp_result["assignment"]["truck"]["truck_id"] == "T001"

        # Duplicate identical EXP_ORDER got idempotent_replay
        assert data["results"][2]["outcome"] == "idempotent_replay"

        # Heavier STD_ORDER (999 kg) routed first on lcv T002; conflicting 200 kg duplicate got conflict
        assert data["results"][3]["outcome"] == "assigned"
        assert data["results"][3]["assignment"]["truck"]["truck_id"] == "T002"
        assert data["results"][0]["outcome"] == "conflict"


def test_batch_prioritizes_heavier_and_specialized_orders_before_light_standard(tmp_path: Path) -> None:
    """Heavier/specialized orders run first so light orders don't consume scarce capabilities."""
    drivers_csv = "\n".join(
        [
            "driver_id,name,licence_class,hazmat_certified,depot,hours_driven_today,on_duty,rating",
            "D001,HMV Driver,HMV,false,DEL,0.0,true,4.8",
            "D002,LMV Driver,LMV,false,DEL,0.0,true,3.8",
        ]
    )
    trucks_csv = "\n".join(
        [
            "truck_id,type,capacity_kg,capacity_m3,gvw_kg,refrigerated,hazmat_approved,depot,status",
            "T001,lcv,2000,12.0,4500,false,false,DEL,available",
            "T002,20ft,7000,38.0,12000,false,false,DEL,available",
        ]
    )
    with _client_with_custom_fleet(tmp_path, drivers_csv, trucks_csv) as client:
        # Express light comes after standard heavy? Wait: two standard orders where light arrives first.
        batch = [
            _order_payload("LIGHT_STD", weight_kg=500.0, volume_m3=2.0, priority="standard"),
            _order_payload("HEAVY_STD", weight_kg=5000.0, volume_m3=20.0, priority="standard"),
        ]
        res = client.post("/orders/route-batch", json=batch)
        assert res.status_code == 200
        data = res.json()
        assert data["processing_order"] == ["HEAVY_STD", "LIGHT_STD"]
        assert data["assigned_count"] == 2
        assert data["results"][1]["assignment"]["driver"]["driver_id"] == "D001"
        assert data["results"][1]["assignment"]["truck"]["truck_id"] == "T002"
        assert data["results"][0]["assignment"]["driver"]["driver_id"] == "D002"
        assert data["results"][0]["assignment"]["truck"]["truck_id"] == "T001"


# ---- Bad Input Handling ----


@pytest.mark.parametrize(
    "bad_payload",
    [
        _order_payload("B1", weight_kg=0),
        _order_payload("B2", volume_m3=-2),
        _order_payload("B3", priority="overnight"),
        _order_payload("B4", pickup_lat=95.0),
        _order_payload("B5", drop_lon=-185.0),
        {k: v for k, v in _order_payload("B6").items() if k != "customer"},
    ],
)
def test_bad_order_input_returns_422(tmp_path: Path, bad_payload: dict) -> None:
    """Malformed or invalid order fields return 422 without server errors."""
    with _sample_client(tmp_path) as client:
        resp = client.post("/orders/route", json=bad_payload)
        assert resp.status_code == 422


def test_empty_batch_returns_422(tmp_path: Path) -> None:
    """Empty batch payloads return 422."""
    with _sample_client(tmp_path) as client:
        assert client.post("/orders/route-batch", json=[]).status_code == 422
        assert client.post("/orders/route-batch", json={"orders": []}).status_code == 422


# ---- End-to-End Sample Dataset Verification ----


def test_batch_route_full_valid_orders_csv_without_double_booking(tmp_path: Path) -> None:
    """Route all 28 valid deduplicated orders from data/orders.csv and verify invariants."""
    orders = load_orders_csv(DATA_DIR / "orders.csv").items
    payload = [order.model_dump(mode="json") for order in orders]

    with _sample_client(tmp_path) as client:
        resp = client.post("/orders/route-batch", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 28
        assert data["conflict_count"] == 0
        assert data["replayed_count"] == 0
        assert data["assigned_count"] + data["unroutable_count"] == 28

        by_id = {item["order_id"]: item for item in data["results"]}

        # Known impossible sample orders fail cleanly with expected blocking rules
        assert by_id["O0020"]["outcome"] == "unroutable"
        assert any(r["rule"] == "rule_2_capacity" for r in by_id["O0020"]["blocking_reasons"])

        assert by_id["O0026"]["outcome"] == "unroutable"
        assert any(r["rule"] == "rule_2_capacity" for r in by_id["O0026"]["blocking_reasons"])

        assert by_id["O0027"]["outcome"] == "unroutable"
        assert any(r["rule"] == "rule_4_hazmat" for r in by_id["O0027"]["blocking_reasons"])

        assert by_id["O0029"]["outcome"] == "unroutable"
        assert any(r["rule"] == "rule_7_driving_hours" for r in by_id["O0029"]["blocking_reasons"])

        # No driver or truck may be assigned to more than one open order
        assignments = client.get("/assignments?status=assigned").json()
        driver_ids = [a["driver_id"] for a in assignments]
        truck_ids = [a["truck_id"] for a in assignments]
        assert len(driver_ids) == len(set(driver_ids))
        assert len(truck_ids) == len(set(truck_ids))
