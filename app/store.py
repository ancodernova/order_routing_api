"""Thread-safe SQLite-backed fleet and assignment state store."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import sqlite3
import threading

from app.config import Settings
from app.data_loader import CsvIssue, load_drivers_csv, load_trucks_csv
from app.models import (
    AssignmentStatus,
    Depot,
    Driver,
    LicenceClass,
    OrderRequest,
    Priority,
    Truck,
    TruckStatus,
    TruckType,
)
from app.routing import RoutingBlocked, find_best_assignment
from app.schemas import (
    AssignmentRecord,
    BatchOrderResult,
    BatchRouteResponse,
    DriverResponse,
    RouteOrderResponse,
    TruckResponse,
)


logger = logging.getLogger(__name__)


class OrderConflictError(Exception):
    """Raised when an order_id already exists with a conflicting payload."""


class AssignmentNotFoundError(Exception):
    """Raised when no assignment exists for the requested order_id."""


class AssignmentStateError(Exception):
    """Raised when an assignment lifecycle transition is invalid for its current status."""


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _canonical_order_json(order: OrderRequest) -> str:
    """Serialize an OrderRequest deterministically for idempotency payload comparison."""
    return json.dumps(order.model_dump(mode="json"), sort_keys=True)


def _batch_priority_key(item: tuple[int, OrderRequest]) -> tuple[int, int, float, float, int]:
    """Order batch items so express, specialized, and heavier loads get priority."""
    idx, order = item
    priority_rank = 0 if order.priority == Priority.EXPRESS else 1
    special_rank = (
        0
        if (order.temp_controlled and order.hazmat)
        else 1
        if order.temp_controlled
        else 2
        if order.hazmat
        else 3
    )
    return (priority_rank, special_rank, -order.weight_kg, -order.volume_m3, idx)


class FleetStore:
    """Persistent, lock-synchronized store for drivers, trucks, and assignments."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = threading.RLock()
        self.startup_issues: list[CsvIssue] = []

        db_target = str(settings.db_path)
        if db_target != ":memory:":
            Path(db_target).parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(
            db_target,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        if db_target != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")

        with self._lock:
            self._init_schema()
            self._seed_if_empty()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """Execute SQLite mutations inside an atomic BEGIN IMMEDIATE transaction."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    def _init_schema(self) -> None:
        """Create tables if they do not exist."""
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS drivers (
                driver_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                licence_class TEXT NOT NULL,
                hazmat_certified INTEGER NOT NULL,
                depot TEXT NOT NULL,
                hours_driven_today REAL NOT NULL,
                on_duty INTEGER NOT NULL,
                rating REAL NOT NULL,
                assigned_order_id TEXT
            );

            CREATE TABLE IF NOT EXISTS trucks (
                truck_id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                capacity_kg REAL NOT NULL,
                capacity_m3 REAL NOT NULL,
                gvw_kg REAL NOT NULL,
                refrigerated INTEGER NOT NULL,
                hazmat_approved INTEGER NOT NULL,
                depot TEXT NOT NULL,
                status TEXT NOT NULL,
                assigned_order_id TEXT
            );

            CREATE TABLE IF NOT EXISTS assignments (
                order_id TEXT PRIMARY KEY,
                customer TEXT NOT NULL,
                priority TEXT NOT NULL,
                status TEXT NOT NULL,
                depot TEXT NOT NULL,
                driver_id TEXT NOT NULL,
                driver_name TEXT NOT NULL,
                truck_id TEXT NOT NULL,
                truck_type TEXT NOT NULL,
                depot_to_pickup_km REAL NOT NULL,
                pickup_to_drop_km REAL NOT NULL,
                distance_km REAL NOT NULL,
                estimated_hours REAL NOT NULL,
                score REAL NOT NULL,
                reason TEXT NOT NULL,
                order_payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                cancelled_at TEXT
            );
            """
        )

    def _seed_if_empty(self) -> None:
        """Load initial drivers and trucks from CSV once when database is fresh."""
        seeded = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'seeded_at'"
        ).fetchone()
        if seeded is not None:
            return

        drivers_res = load_drivers_csv(self._settings.drivers_csv_path)
        trucks_res = load_trucks_csv(self._settings.trucks_csv_path)
        self.startup_issues = [*drivers_res.issues, *trucks_res.issues]

        with self._transaction():
            self._conn.executemany(
                """
                INSERT INTO drivers (
                    driver_id, name, licence_class, hazmat_certified, depot,
                    hours_driven_today, on_duty, rating, assigned_order_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        d.driver_id,
                        d.name,
                        d.licence_class.value,
                        int(d.hazmat_certified),
                        d.depot.value,
                        d.hours_driven_today,
                        int(d.on_duty),
                        d.rating,
                        d.assigned_order_id,
                    )
                    for d in drivers_res.items
                ],
            )
            self._conn.executemany(
                """
                INSERT INTO trucks (
                    truck_id, type, capacity_kg, capacity_m3, gvw_kg,
                    refrigerated, hazmat_approved, depot, status, assigned_order_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        t.truck_id,
                        t.type.value,
                        t.capacity_kg,
                        t.capacity_m3,
                        t.gvw_kg,
                        int(t.refrigerated),
                        int(t.hazmat_approved),
                        t.depot.value,
                        t.status.value,
                        t.assigned_order_id,
                    )
                    for t in trucks_res.items
                ],
            )
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES ('seeded_at', ?)",
                (_utc_now_iso(),),
            )

        logger.info(
            "Seeded fleet database with %d drivers and %d trucks (%d CSV issue(s)).",
            len(drivers_res.items),
            len(trucks_res.items),
            len(self.startup_issues),
        )

    @staticmethod
    def _row_to_driver(row: sqlite3.Row) -> Driver:
        return Driver(
            driver_id=row["driver_id"],
            name=row["name"],
            licence_class=LicenceClass(row["licence_class"]),
            hazmat_certified=bool(row["hazmat_certified"]),
            depot=Depot(row["depot"]),
            hours_driven_today=row["hours_driven_today"],
            on_duty=bool(row["on_duty"]),
            rating=row["rating"],
            assigned_order_id=row["assigned_order_id"],
        )

    @staticmethod
    def _row_to_truck(row: sqlite3.Row) -> Truck:
        return Truck(
            truck_id=row["truck_id"],
            type=TruckType(row["type"]),
            capacity_kg=row["capacity_kg"],
            capacity_m3=row["capacity_m3"],
            gvw_kg=row["gvw_kg"],
            refrigerated=bool(row["refrigerated"]),
            hazmat_approved=bool(row["hazmat_approved"]),
            depot=Depot(row["depot"]),
            status=TruckStatus(row["status"]),
            assigned_order_id=row["assigned_order_id"],
        )

    @staticmethod
    def _row_to_assignment(row: sqlite3.Row) -> AssignmentRecord:
        return AssignmentRecord(
            order_id=row["order_id"],
            customer=row["customer"],
            priority=Priority(row["priority"]),
            status=AssignmentStatus(row["status"]),
            depot=Depot(row["depot"]),
            driver_id=row["driver_id"],
            driver_name=row["driver_name"],
            truck_id=row["truck_id"],
            truck_type=TruckType(row["truck_type"]),
            depot_to_pickup_km=row["depot_to_pickup_km"],
            pickup_to_drop_km=row["pickup_to_drop_km"],
            distance_km=row["distance_km"],
            estimated_hours=row["estimated_hours"],
            score=row["score"],
            reason=row["reason"],
            created_at=row["created_at"],
            completed_at=row["completed_at"],
            cancelled_at=row["cancelled_at"],
        )

    def _get_driver(self, driver_id: str) -> Driver:
        row = self._conn.execute(
            "SELECT * FROM drivers WHERE driver_id = ?", (driver_id,)
        ).fetchone()
        if row is None:
            raise RuntimeError(f"Missing driver record {driver_id!r}")
        return self._row_to_driver(row)

    def _get_truck(self, truck_id: str) -> Truck:
        row = self._conn.execute(
            "SELECT * FROM trucks WHERE truck_id = ?", (truck_id,)
        ).fetchone()
        if row is None:
            raise RuntimeError(f"Missing truck record {truck_id!r}")
        return self._row_to_truck(row)

    def _fetch_all_drivers(self) -> list[Driver]:
        rows = self._conn.execute("SELECT * FROM drivers ORDER BY driver_id").fetchall()
        return [self._row_to_driver(r) for r in rows]

    def _fetch_all_trucks(self) -> list[Truck]:
        rows = self._conn.execute("SELECT * FROM trucks ORDER BY truck_id").fetchall()
        return [self._row_to_truck(r) for r in rows]

    def list_drivers(self, available_only: bool = False) -> list[DriverResponse]:
        """List all drivers or only drivers currently on duty and unassigned."""
        with self._lock:
            drivers = self._fetch_all_drivers()
            if available_only:
                drivers = [d for d in drivers if d.is_available]
            return [DriverResponse.from_driver(d) for d in drivers]

    def list_trucks(self, available_only: bool = False) -> list[TruckResponse]:
        """List all trucks or only trucks currently available and unassigned."""
        with self._lock:
            trucks = self._fetch_all_trucks()
            if available_only:
                trucks = [t for t in trucks if t.is_available]
            return [TruckResponse.from_truck(t) for t in trucks]

    def list_assignments(
        self, status: AssignmentStatus | None = None
    ) -> list[AssignmentRecord]:
        """List all assignments, optionally filtered by lifecycle status."""
        with self._lock:
            if status is None:
                rows = self._conn.execute(
                    "SELECT * FROM assignments ORDER BY created_at, order_id"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM assignments WHERE status = ? ORDER BY created_at, order_id",
                    (status.value,),
                ).fetchall()
            return [self._row_to_assignment(r) for r in rows]

    def get_assignment(self, order_id: str) -> AssignmentRecord | None:
        """Fetch a single assignment by order_id."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE order_id = ?", (order_id,)
            ).fetchone()
            return self._row_to_assignment(row) if row is not None else None

    def _route_order_unlocked(
        self, order: OrderRequest
    ) -> RouteOrderResponse | RoutingBlocked:
        """Route one order assuming self._lock is already held."""
        canonical_payload = _canonical_order_json(order)
        existing_row = self._conn.execute(
            "SELECT * FROM assignments WHERE order_id = ?", (order.order_id,)
        ).fetchone()

        if existing_row is not None and existing_row["status"] in (
            AssignmentStatus.ASSIGNED.value,
            AssignmentStatus.COMPLETED.value,
        ):
            if existing_row["order_payload_json"] != canonical_payload:
                raise OrderConflictError(
                    f"Order {order.order_id} is already {existing_row['status']} with different details."
                )
            driver = self._get_driver(existing_row["driver_id"])
            truck = self._get_truck(existing_row["truck_id"])
            return RouteOrderResponse(
                order_id=existing_row["order_id"],
                status=AssignmentStatus(existing_row["status"]),
                idempotent_replay=True,
                depot=Depot(existing_row["depot"]),
                driver=DriverResponse.from_driver(driver),
                truck=TruckResponse.from_truck(truck),
                depot_to_pickup_km=existing_row["depot_to_pickup_km"],
                pickup_to_drop_km=existing_row["pickup_to_drop_km"],
                distance_km=existing_row["distance_km"],
                estimated_hours=existing_row["estimated_hours"],
                score=existing_row["score"],
                reason=existing_row["reason"],
                created_at=existing_row["created_at"],
            )

        drivers = self._fetch_all_drivers()
        trucks = self._fetch_all_trucks()
        match = find_best_assignment(order, drivers, trucks)
        if isinstance(match, RoutingBlocked):
            return match

        created_at = _utc_now_iso()
        with self._transaction():
            driver_cur = self._conn.execute(
                """
                UPDATE drivers
                SET assigned_order_id = ?
                WHERE driver_id = ? AND assigned_order_id IS NULL AND on_duty = 1
                """,
                (order.order_id, match.driver.driver_id),
            )
            truck_cur = self._conn.execute(
                """
                UPDATE trucks
                SET assigned_order_id = ?
                WHERE truck_id = ? AND assigned_order_id IS NULL AND status = 'available'
                """,
                (order.order_id, match.truck.truck_id),
            )
            if driver_cur.rowcount != 1 or truck_cur.rowcount != 1:
                raise RuntimeError("Failed to reserve driver and truck atomically")

            self._conn.execute(
                """
                INSERT OR REPLACE INTO assignments (
                    order_id, customer, priority, status, depot,
                    driver_id, driver_name, truck_id, truck_type,
                    depot_to_pickup_km, pickup_to_drop_km, distance_km,
                    estimated_hours, score, reason, order_payload_json,
                    created_at, completed_at, cancelled_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (
                    order.order_id,
                    order.customer,
                    order.priority.value,
                    AssignmentStatus.ASSIGNED.value,
                    match.depot.value,
                    match.driver.driver_id,
                    match.driver.name,
                    match.truck.truck_id,
                    match.truck.type.value,
                    match.depot_to_pickup_km,
                    match.pickup_to_drop_km,
                    match.total_distance_km,
                    match.estimated_hours,
                    match.score,
                    match.reason,
                    canonical_payload,
                    created_at,
                ),
            )

        updated_driver = match.driver.model_copy(update={"assigned_order_id": order.order_id})
        updated_truck = match.truck.model_copy(update={"assigned_order_id": order.order_id})
        return RouteOrderResponse(
            order_id=order.order_id,
            status=AssignmentStatus.ASSIGNED,
            idempotent_replay=False,
            depot=match.depot,
            driver=DriverResponse.from_driver(updated_driver),
            truck=TruckResponse.from_truck(updated_truck),
            depot_to_pickup_km=match.depot_to_pickup_km,
            pickup_to_drop_km=match.pickup_to_drop_km,
            distance_km=match.total_distance_km,
            estimated_hours=match.estimated_hours,
            score=match.score,
            reason=match.reason,
            created_at=created_at,
        )

    def route_order(self, order: OrderRequest) -> RouteOrderResponse | RoutingBlocked:
        """Atomically route a single order (with idempotent retry handling)."""
        with self._lock:
            return self._route_order_unlocked(order)

    def route_batch(self, orders: list[OrderRequest]) -> BatchRouteResponse:
        """Route a batch of orders atomically in priority-and-constraint order."""
        with self._lock:
            prioritized = sorted(enumerate(orders), key=_batch_priority_key)
            processing_order = [order.order_id for _, order in prioritized]
            results_by_index: dict[int, BatchOrderResult] = {}

            assigned_count = 0
            replayed_count = 0
            unroutable_count = 0
            conflict_count = 0

            for original_index, order in prioritized:
                try:
                    outcome = self._route_order_unlocked(order)
                except OrderConflictError as exc:
                    conflict_count += 1
                    results_by_index[original_index] = BatchOrderResult(
                        order_id=order.order_id,
                        outcome="conflict",
                        message=str(exc),
                    )
                    continue

                if isinstance(outcome, RoutingBlocked):
                    unroutable_count += 1
                    results_by_index[original_index] = BatchOrderResult(
                        order_id=order.order_id,
                        outcome="unroutable",
                        message=outcome.message,
                        blocking_reasons=outcome.blocking_reasons,
                    )
                elif outcome.idempotent_replay:
                    replayed_count += 1
                    results_by_index[original_index] = BatchOrderResult(
                        order_id=order.order_id,
                        outcome="idempotent_replay",
                        assignment=outcome,
                        message="Order already routed; returned existing assignment.",
                    )
                else:
                    assigned_count += 1
                    results_by_index[original_index] = BatchOrderResult(
                        order_id=order.order_id,
                        outcome="assigned",
                        assignment=outcome,
                    )

            ordered_results = [results_by_index[i] for i in range(len(orders))]
            return BatchRouteResponse(
                total=len(orders),
                assigned_count=assigned_count,
                replayed_count=replayed_count,
                unroutable_count=unroutable_count,
                conflict_count=conflict_count,
                processing_order=processing_order,
                results=ordered_results,
            )

    def cancel_assignment(self, order_id: str) -> AssignmentRecord:
        """Cancel an open assignment and free both driver and truck."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE order_id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise AssignmentNotFoundError(f"Assignment {order_id!r} not found.")

            current_status = AssignmentStatus(row["status"])
            if current_status != AssignmentStatus.ASSIGNED:
                raise AssignmentStateError(
                    f"Cannot cancel order {order_id!r} because its status is {current_status.value}."
                )

            cancelled_at = _utc_now_iso()
            with self._transaction():
                self._conn.execute(
                    "UPDATE assignments SET status = ?, cancelled_at = ? WHERE order_id = ?",
                    (AssignmentStatus.CANCELLED.value, cancelled_at, order_id),
                )
                self._conn.execute(
                    "UPDATE drivers SET assigned_order_id = NULL WHERE driver_id = ? AND assigned_order_id = ?",
                    (row["driver_id"], order_id),
                )
                self._conn.execute(
                    "UPDATE trucks SET assigned_order_id = NULL WHERE truck_id = ? AND assigned_order_id = ?",
                    (row["truck_id"], order_id),
                )

            updated = self._conn.execute(
                "SELECT * FROM assignments WHERE order_id = ?", (order_id,)
            ).fetchone()
            assert updated is not None
            return self._row_to_assignment(updated)

    def complete_assignment(self, order_id: str) -> AssignmentRecord:
        """Mark an assignment delivered, free truck and driver, and add trip hours to driver."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE order_id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise AssignmentNotFoundError(f"Assignment {order_id!r} not found.")

            current_status = AssignmentStatus(row["status"])
            if current_status != AssignmentStatus.ASSIGNED:
                raise AssignmentStateError(
                    f"Cannot complete order {order_id!r} because its status is {current_status.value}."
                )

            completed_at = _utc_now_iso()
            driver = self._get_driver(row["driver_id"])
            updated_hours = round(driver.hours_driven_today + row["estimated_hours"], 2)

            with self._transaction():
                self._conn.execute(
                    "UPDATE assignments SET status = ?, completed_at = ? WHERE order_id = ?",
                    (AssignmentStatus.COMPLETED.value, completed_at, order_id),
                )
                self._conn.execute(
                    """
                    UPDATE drivers
                    SET assigned_order_id = NULL, hours_driven_today = ?
                    WHERE driver_id = ? AND assigned_order_id = ?
                    """,
                    (updated_hours, row["driver_id"], order_id),
                )
                self._conn.execute(
                    "UPDATE trucks SET assigned_order_id = NULL WHERE truck_id = ? AND assigned_order_id = ?",
                    (row["truck_id"], order_id),
                )

            updated = self._conn.execute(
                "SELECT * FROM assignments WHERE order_id = ?", (order_id,)
            ).fetchone()
            assert updated is not None
            return self._row_to_assignment(updated)

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()
