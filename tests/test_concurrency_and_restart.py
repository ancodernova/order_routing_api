"""Tests for concurrent routing safety, restart persistence, and untrusted startup CSVs."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading

from fastapi.testclient import TestClient
import pytest

from app.config import DATA_DIR, DEPOT_COORDINATES, Settings
from app.main import create_app


def _order_payload(order_id: str, **overrides: object) -> dict:
    lat, lon = DEPOT_COORDINATES["DEL"]
    payload = {
        "order_id": order_id,
        "customer": "Customer Conc",
        "pickup_lat": lat + 0.01,
        "pickup_lon": lon + 0.01,
        "drop_lat": lat + 0.03,
        "drop_lon": lon + 0.03,
        "weight_kg": 250.0,
        "volume_m3": 1.5,
        "temp_controlled": False,
        "hazmat": False,
        "priority": "standard",
    }
    payload.update(overrides)
    return payload


def test_concurrent_different_orders_never_double_book(tmp_path: Path) -> None:
    """Simultaneous POST /orders/route requests cannot reserve the same driver or truck twice."""
    drivers_csv = "\n".join(
        [
            "driver_id,name,licence_class,hazmat_certified,depot,hours_driven_today,on_duty,rating",
            "D001,Driver One,LMV,false,DEL,0.0,true,4.2",
            "D002,Driver Two,LMV,false,DEL,0.0,true,4.3",
            "D003,Driver Three,LMV,false,DEL,0.0,true,4.4",
        ]
    )
    trucks_csv = "\n".join(
        [
            "truck_id,type,capacity_kg,capacity_m3,gvw_kg,refrigerated,hazmat_approved,depot,status",
            "T001,mini,750,4.0,1800,false,false,DEL,available",
            "T002,lcv,2000,12.0,4500,false,false,DEL,available",
            "T003,14ft,4000,22.0,7000,false,true,DEL,available",
        ]
    )
    drivers_path = tmp_path / "drivers.csv"
    trucks_path = tmp_path / "trucks.csv"
    drivers_path.write_text(drivers_csv, encoding="utf-8")
    trucks_path.write_text(trucks_csv, encoding="utf-8")

    settings = Settings(
        drivers_csv_path=drivers_path,
        trucks_csv_path=trucks_path,
        db_path=tmp_path / "concurrent.db",
    )

    total_threads = 12
    barrier = threading.Barrier(total_threads)

    with TestClient(create_app(settings)) as client:
        def send_order(idx: int) -> int:
            barrier.wait(timeout=5)
            resp = client.post("/orders/route", json=_order_payload(f"CONC_{idx:02d}"))
            return resp.status_code

        with ThreadPoolExecutor(max_workers=total_threads) as pool:
            statuses = list(pool.map(send_order, range(total_threads)))

        assert statuses.count(200) == 3
        assert statuses.count(422) == total_threads - 3

        assignments = client.get("/assignments").json()
        assert len(assignments) == 3
        assert len({a["driver_id"] for a in assignments}) == 3
        assert len({a["truck_id"] for a in assignments}) == 3


def test_concurrent_retries_same_order_id_reserve_only_once(tmp_path: Path) -> None:
    """Simultaneous retries of the same order_id result in exactly one reservation."""
    settings = Settings(
        drivers_csv_path=DATA_DIR / "drivers.csv",
        trucks_csv_path=DATA_DIR / "trucks.csv",
        db_path=tmp_path / "retry_concurrent.db",
    )

    total_threads = 8
    barrier = threading.Barrier(total_threads)
    payload = _order_payload("SAME_ORDER_RACE")

    with TestClient(create_app(settings)) as client:
        def send_retry(_: int) -> tuple[int, str, str]:
            barrier.wait(timeout=5)
            resp = client.post("/orders/route", json=payload)
            body = resp.json()
            return resp.status_code, body["driver"]["driver_id"], body["truck"]["truck_id"]

        with ThreadPoolExecutor(max_workers=total_threads) as pool:
            results = list(pool.map(send_retry, range(total_threads)))

        assert all(status_code == 200 for status_code, _, _ in results)
        assert len({(driver_id, truck_id) for _, driver_id, truck_id in results}) == 1
        assert len(client.get("/assignments").json()) == 1


def test_state_and_idempotency_survive_service_restart(tmp_path: Path) -> None:
    """Open assignments, completed driver hours, and idempotency persist across restarts."""
    db_file = tmp_path / "persistent.db"
    settings = Settings(
        drivers_csv_path=DATA_DIR / "drivers.csv",
        trucks_csv_path=DATA_DIR / "trucks.csv",
        db_path=db_file,
    )

    order_open = _order_payload("PERSIST_OPEN")
    order_done = _order_payload("PERSIST_DONE")

    # First service instance
    with TestClient(create_app(settings)) as client1:
        r_open = client1.post("/orders/route", json=order_open).json()
        r_done = client1.post("/orders/route", json=order_done).json()
        client1.post("/assignments/PERSIST_DONE/complete")
        open_driver_id = r_open["driver"]["driver_id"]
        open_truck_id = r_open["truck"]["truck_id"]
        done_driver_id = r_done["driver"]["driver_id"]
        expected_done_hours = round(
            r_done["driver"]["hours_driven_today"] + r_done["estimated_hours"], 2
        )

    # Simulated restart: brand new FastAPI app + FleetStore pointing at same SQLite file
    with TestClient(create_app(settings)) as client2:
        # Open assignment and resource locks survived
        open_rec = client2.get("/assignments/PERSIST_OPEN")
        assert open_rec.status_code == 200
        assert open_rec.json()["status"] == "assigned"

        avail_drivers = {d["driver_id"] for d in client2.get("/drivers?available_only=true").json()}
        avail_trucks = {t["truck_id"] for t in client2.get("/trucks?available_only=true").json()}
        assert open_driver_id not in avail_drivers
        assert open_truck_id not in avail_trucks

        # Completed hours survived
        all_drivers = {d["driver_id"]: d for d in client2.get("/drivers").json()}
        assert all_drivers[done_driver_id]["hours_driven_today"] == expected_done_hours
        assert all_drivers[done_driver_id]["available"] is True

        # Retry after restart is idempotent
        replay = client2.post("/orders/route", json=order_open)
        assert replay.status_code == 200
        assert replay.json()["idempotent_replay"] is True
        assert replay.json()["driver"]["driver_id"] == open_driver_id
        assert replay.json()["truck"]["truck_id"] == open_truck_id


def test_app_boots_cleanly_with_corrupt_csv_rows_and_env_db_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Service ignores corrupt CSV rows on startup and honors ORDER_ROUTING_DB_PATH."""
    drivers_csv = tmp_path / "drivers.csv"
    trucks_csv = tmp_path / "trucks.csv"
    drivers_csv.write_text(
        "\n".join(
            [
                "driver_id,name,licence_class,hazmat_certified,depot,hours_driven_today,on_duty,rating",
                "D001,Bad Bool,LMV,maybe,DEL,0,true,4.5",
                "D002,Valid Driver,LMV,false,DEL,1.0,true,4.5",
            ]
        ),
        encoding="utf-8",
    )
    trucks_csv.write_text(
        "\n".join(
            [
                "truck_id,type,capacity_kg,capacity_m3,gvw_kg,refrigerated,hazmat_approved,depot,status",
                "T001,mini,-10,4.0,1800,false,false,DEL,available",
                "T002,mini,750,4.0,1800,false,false,DEL,available",
            ]
        ),
        encoding="utf-8",
    )

    env_db = tmp_path / "env_override.db"
    monkeypatch.setenv("ORDER_ROUTING_DB_PATH", str(env_db))
    env_settings = Settings.from_env()
    custom_settings = Settings(
        drivers_csv_path=drivers_csv,
        trucks_csv_path=trucks_csv,
        db_path=env_settings.db_path,
    )

    with TestClient(create_app(custom_settings)) as client:
        drivers = client.get("/drivers").json()
        trucks = client.get("/trucks").json()
        assert [d["driver_id"] for d in drivers] == ["D002"]
        assert [t["truck_id"] for t in trucks] == ["T002"]

        route = client.post("/orders/route", json=_order_payload("O_CLEAN"))
        assert route.status_code == 200
        assert env_db.is_file()
