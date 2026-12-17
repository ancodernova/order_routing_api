# Order Routing API

A FastAPI service that routes delivery orders to the optimal valid **(driver, truck)** pair across four depots (`DEL`, `BOM`, `BLR`, `HYD`), enforces all hard operational rules, explains every decision or rejection clearly, and handles retries, concurrency, batch prioritization, malformed inputs, and service restarts safely.

---

## Project Structure

```text
order_routing_api/
├── ASSIGNMENT.md              # Original assignment specification
├── README.md                  # Service documentation, scoring rule, and output references
├── pyproject.toml             # Python 3.11 project & dependencies (managed with uv)
├── uv.lock                    # Locked dependency versions
├── data/
│   ├── drivers.csv            # Initial fleet driver roster (30 drivers)
│   ├── trucks.csv             # Initial fleet vehicle roster (32 trucks)
│   └── orders.csv             # Sample orders including deliberate edge cases
├── docs/
│   └── DATA_DICTIONARY.md     # Column definitions and depot coordinates
├── scripts/
│   └── generate_sample_data.py
├── app/
│   ├── config.py              # Domain constants, depot coordinates, and Settings
│   ├── models.py              # Pydantic domain models and strict request validation
│   ├── geo.py                 # Haversine distance (R = 6,371 km) and trip estimation
│   ├── data_loader.py         # Defensive CSV loaders for drivers, trucks, and orders
│   ├── routing.py             # 8 hard rules, soft scoring, and rejection diagnostics
│   ├── schemas.py             # HTTP request/response DTOs
│   ├── store.py               # Thread-safe SQLite-backed FleetStore
│   └── main.py                # FastAPI application and endpoints
└── tests/                     # Automated unit, integration, concurrency, and restart tests
```

---

## Setup and Running

### Prerequisites
- Python **3.11+**
- [`uv`](https://docs.astral.sh/uv/)

### Install Dependencies
```bash
uv sync
```

### Start the Service
```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

- Interactive Swagger/OpenAPI docs: `http://127.0.0.1:8000/docs`
- State is persisted in `routing_state.db` at the repository root (configurable via `ORDER_ROUTING_DB_PATH`). Delete the `.db` file to reset fleet state back to the CSV baseline.

### Run All Tests (One Command)
```bash
uv run pytest -v
```

**Test Run Output Reference:**
```text
============================= test session starts ==============================
70 passed, 1 warning in 0.56s
```
*(The single warning is Starlette's `httpx` vs `httpx2` deprecation notice inside `TestClient`.)*

---

## API Endpoints & Output References

### 1. `GET /health`
Check whether the service is up.

```bash
curl -s http://127.0.0.1:8000/health
```
**Output Reference (`200 OK`):**
```json
{
  "status": "ok",
  "service": "Order Routing API",
  "version": "0.1.0"
}
```

---

### 2. `GET /drivers` and `GET /trucks`
List current fleet state, optionally filtering to available (unassigned and on-duty / operational) resources via `?available_only=true`.

```bash
curl -s "http://127.0.0.1:8000/drivers?available_only=true"
curl -s "http://127.0.0.1:8000/trucks?available_only=true"
```
**Output Reference — `GET /drivers?available_only=true` (first entry shown, `200 OK`):**
```json
[
  {
    "driver_id": "D003",
    "name": "Sunil Sharma",
    "licence_class": "HMV",
    "hazmat_certified": true,
    "depot": "BLR",
    "hours_driven_today": 0.0,
    "on_duty": true,
    "rating": 4.3,
    "assigned_order_id": null,
    "available": true
  }
]
```
**Output Reference — `GET /trucks?available_only=true` (first entry shown, `200 OK`):**
```json
[
  {
    "truck_id": "T001",
    "type": "mini",
    "capacity_kg": 750.0,
    "capacity_m3": 4.0,
    "gvw_kg": 1800.0,
    "refrigerated": false,
    "hazmat_approved": false,
    "depot": "DEL",
    "status": "available",
    "assigned_order_id": null,
    "available": true
  }
]
```

---

### 3. `POST /orders/route`
Route a single order to the highest-scoring valid `(driver, truck)` pair.

```bash
curl -s -X POST http://127.0.0.1:8000/orders/route \
  -H "Content-Type: application/json" \
  -d '{
    "order_id": "ORD-1001",
    "customer": "Customer 13",
    "pickup_lat": 19.0625,
    "pickup_lon": 72.8046,
    "drop_lat": 19.8629,
    "drop_lon": 73.0565,
    "weight_kg": 2704,
    "volume_m3": 17.0,
    "temp_controlled": true,
    "hazmat": false,
    "priority": "standard"
  }'
```
**Output Reference — Successful Routing (`200 OK`):**
```json
{
  "order_id": "ORD-1001",
  "status": "assigned",
  "idempotent_replay": false,
  "depot": "BOM",
  "driver": {
    "driver_id": "D022",
    "name": "Pradeep Naik",
    "licence_class": "LMV",
    "hazmat_certified": false,
    "depot": "BOM",
    "hours_driven_today": 1.5,
    "on_duty": true,
    "rating": 4.8,
    "assigned_order_id": "ORD-1001",
    "available": false
  },
  "truck": {
    "truck_id": "T015",
    "type": "reefer",
    "capacity_kg": 3000.0,
    "capacity_m3": 18.0,
    "gvw_kg": 7400.0,
    "refrigerated": true,
    "hazmat_approved": false,
    "depot": "BOM",
    "status": "available",
    "assigned_order_id": "ORD-1001",
    "available": false
  },
  "depot_to_pickup_km": 7.83,
  "pickup_to_drop_km": 92.84,
  "distance_km": 100.66,
  "estimated_hours": 3.02,
  "score": 94.9828,
  "reason": "Dispatched from BOM (7.8 km to pickup, 3.02h est. trip) out of 5 valid pair(s): selected reefer truck T015 (90% weight, 94% volume used); refrigerated as required; preserving hazmat trucks with driver D022 (Pradeep Naik, rating 4.8/5.0, 1.5h driven today); preserving HMV drivers; preserving hazmat-certified drivers.",
  "created_at": "2026-12-17T16:48:11.022275+00:00"
}
```

**Output Reference — Idempotent Retry with Identical Payload (`200 OK`):**
Retrying the exact same request returns the existing assignment with `"idempotent_replay": true` and reserves no additional driver or truck. (Retrying the same `order_id` with different attributes returns `409 Conflict`.)

**Output Reference — Unroutable Order (`422 Unprocessable Entity`):**
```bash
curl -s -X POST http://127.0.0.1:8000/orders/route \
  -H "Content-Type: application/json" \
  -d '{
    "order_id": "ORD-1002",
    "customer": "Customer 07",
    "pickup_lat": 19.07,
    "pickup_lon": 72.88,
    "drop_lat": 19.20,
    "drop_lon": 72.90,
    "weight_kg": 500,
    "volume_m3": 2.0,
    "temp_controlled": true,
    "hazmat": true,
    "priority": "express"
  }'
```
```json
{
  "order_id": "ORD-1002",
  "status": "unroutable",
  "message": "Order ORD-1002 cannot be routed: Order is hazmat, but no driver at BOM is hazmat-certified.",
  "blocking_reasons": [
    {
      "rule": "rule_4_hazmat",
      "reason": "Order is hazmat, but no driver at BOM is hazmat-certified."
    }
  ]
}
```

---

### 4. `POST /orders/route-batch`
Route a list of orders in one atomic batch. Accepts either `{"orders": [...]}` or a raw JSON array `[...]`.

```bash
curl -s -X POST http://127.0.0.1:8000/orders/route-batch \
  -H "Content-Type: application/json" \
  -d '{
    "orders": [
      {
        "order_id": "ORD-1003",
        "customer": "Customer 04",
        "pickup_lat": 28.5355,
        "pickup_lon": 77.2173,
        "drop_lat": 28.6570,
        "drop_lon": 77.9122,
        "weight_kg": 450,
        "volume_m3": 2.2,
        "temp_controlled": false,
        "hazmat": false,
        "priority": "standard"
      },
      {
        "order_id": "ORD-1004",
        "customer": "Customer 15",
        "pickup_lat": 28.5355,
        "pickup_lon": 77.2173,
        "drop_lat": 29.0749,
        "drop_lon": 76.5703,
        "weight_kg": 700,
        "volume_m3": 3.5,
        "temp_controlled": false,
        "hazmat": false,
        "priority": "express"
      },
      {
        "order_id": "ORD-1005",
        "customer": "Customer 03",
        "pickup_lat": 28.61,
        "pickup_lon": 77.21,
        "drop_lat": 28.70,
        "drop_lon": 77.10,
        "weight_kg": 9000,
        "volume_m3": 30.0,
        "temp_controlled": false,
        "hazmat": false,
        "priority": "standard"
      }
    ]
  }'
```
**Output Reference (`200 OK`):**
```json
{
  "total": 3,
  "assigned_count": 2,
  "replayed_count": 0,
  "unroutable_count": 1,
  "conflict_count": 0,
  "processing_order": ["ORD-1004", "ORD-1005", "ORD-1003"],
  "results": [
    {
      "order_id": "ORD-1003",
      "outcome": "assigned",
      "assignment": {
        "order_id": "ORD-1003",
        "status": "assigned",
        "idempotent_replay": false,
        "depot": "DEL",
        "driver": { "driver_id": "D025", "name": "Ravi Patil", "rating": 4.2, "available": false },
        "truck": { "truck_id": "T002", "type": "mini", "capacity_kg": 750.0, "available": false },
        "depot_to_pickup_km": 8.76,
        "pickup_to_drop_km": 69.18,
        "distance_km": 77.93,
        "estimated_hours": 2.45,
        "score": 77.5245,
        "reason": "Dispatched from DEL (8.8 km to pickup, 2.45h est. trip) out of 20 valid pair(s): selected mini truck T002 (60% weight, 55% volume used); preserving refrigerated fleet; preserving hazmat trucks with driver D025 (Ravi Patil, rating 4.2/5.0, 6h driven today); preserving HMV drivers; preserving hazmat-certified drivers."
      },
      "message": null,
      "blocking_reasons": []
    },
    {
      "order_id": "ORD-1004",
      "outcome": "assigned",
      "assignment": {
        "order_id": "ORD-1004",
        "status": "assigned",
        "idempotent_replay": false,
        "depot": "DEL",
        "driver": { "driver_id": "D005", "name": "Anil Reddy", "rating": 4.3, "available": false },
        "truck": { "truck_id": "T001", "type": "mini", "capacity_kg": 750.0, "available": false },
        "depot_to_pickup_km": 8.76,
        "pickup_to_drop_km": 87.01,
        "distance_km": 95.77,
        "estimated_hours": 2.89,
        "score": 84.0411,
        "reason": "Dispatched from DEL (8.8 km to pickup, 2.89h est. trip) out of 29 valid pair(s): selected mini truck T001 (93% weight, 88% volume used); preserving refrigerated fleet; preserving hazmat trucks with driver D005 (Anil Reddy, rating 4.3/5.0, 1.5h driven today); prioritized rating for express delivery; preserving HMV drivers; preserving hazmat-certified drivers."
      },
      "message": null,
      "blocking_reasons": []
    },
    {
      "order_id": "ORD-1005",
      "outcome": "unroutable",
      "assignment": null,
      "message": "Order ORD-1005 cannot be routed: Order (9000 kg, 30 m3) exceeds capacity of every truck at eligible depot(s) DEL (max available: 7000 kg, 38 m3).",
      "blocking_reasons": [
        {
          "rule": "rule_2_capacity",
          "reason": "Order (9000 kg, 30 m3) exceeds capacity of every truck at eligible depot(s) DEL (max available: 7000 kg, 38 m3)."
        }
      ]
    }
  ]
}
```
*(Fields on `driver` and `truck` abbreviated above for readability; full `DriverResponse` and `TruckResponse` fields are returned.)*

---

### 5. `GET /assignments` and `GET /assignments/{order_id}`
Inspect all assignments (with optional `?status=assigned|completed|cancelled`) or fetch a single order assignment.

```bash
curl -s "http://127.0.0.1:8000/assignments?status=assigned"
curl -s http://127.0.0.1:8000/assignments/ORD-1001
```
**Output Reference — `GET /assignments/ORD-1001` (`200 OK`):**
```json
{
  "order_id": "ORD-1001",
  "customer": "Customer 13",
  "priority": "standard",
  "status": "assigned",
  "depot": "BOM",
  "driver_id": "D022",
  "driver_name": "Pradeep Naik",
  "truck_id": "T015",
  "truck_type": "reefer",
  "depot_to_pickup_km": 7.83,
  "pickup_to_drop_km": 92.84,
  "distance_km": 100.66,
  "estimated_hours": 3.02,
  "score": 94.9828,
  "reason": "Dispatched from BOM (7.8 km to pickup, 3.02h est. trip) out of 5 valid pair(s): selected reefer truck T015 (90% weight, 94% volume used); refrigerated as required; preserving hazmat trucks with driver D022 (Pradeep Naik, rating 4.8/5.0, 1.5h driven today); preserving HMV drivers; preserving hazmat-certified drivers.",
  "created_at": "2026-12-17T16:48:11.022275+00:00",
  "completed_at": null,
  "cancelled_at": null
}
```

---

### 6. `POST /assignments/{order_id}/complete`
Mark an open assignment delivered, free both the truck and driver for new dispatches, and add `estimated_hours` to the driver's `hours_driven_today`.

```bash
curl -s -X POST http://127.0.0.1:8000/assignments/ORD-1001/complete
```
**Output Reference (`200 OK`):**
```json
{
  "order_id": "ORD-1001",
  "customer": "Customer 13",
  "priority": "standard",
  "status": "completed",
  "depot": "BOM",
  "driver_id": "D022",
  "driver_name": "Pradeep Naik",
  "truck_id": "T015",
  "truck_type": "reefer",
  "depot_to_pickup_km": 7.83,
  "pickup_to_drop_km": 92.84,
  "distance_km": 100.66,
  "estimated_hours": 3.02,
  "score": 94.9828,
  "reason": "Dispatched from BOM (7.8 km to pickup, 3.02h est. trip) out of 5 valid pair(s): selected reefer truck T015 (90% weight, 94% volume used); refrigerated as required; preserving hazmat trucks with driver D022 (Pradeep Naik, rating 4.8/5.0, 1.5h driven today); preserving HMV drivers; preserving hazmat-certified drivers.",
  "created_at": "2026-12-17T16:48:11.022275+00:00",
  "completed_at": "2026-12-17T16:48:11.031646+00:00",
  "cancelled_at": null
}
```

---

### 7. `DELETE /assignments/{order_id}`
Cancel an open assignment and immediately free both its driver and truck without adding driving hours.

```bash
curl -s -X DELETE http://127.0.0.1:8000/assignments/ORD-1003
```
**Output Reference (`200 OK`):**
```json
{
  "order_id": "ORD-1003",
  "customer": "Customer 04",
  "priority": "standard",
  "status": "cancelled",
  "depot": "DEL",
  "driver_id": "D025",
  "driver_name": "Ravi Patil",
  "truck_id": "T002",
  "truck_type": "mini",
  "depot_to_pickup_km": 8.76,
  "pickup_to_drop_km": 69.18,
  "distance_km": 77.93,
  "estimated_hours": 2.45,
  "score": 77.5245,
  "reason": "Dispatched from DEL (8.8 km to pickup, 2.45h est. trip) out of 20 valid pair(s): selected mini truck T002 (60% weight, 55% volume used); preserving refrigerated fleet; preserving hazmat trucks with driver D025 (Ravi Patil, rating 4.2/5.0, 6h driven today); preserving HMV drivers; preserving hazmat-certified drivers.",
  "created_at": "2026-12-17T16:48:11.028672+00:00",
  "completed_at": null,
  "cancelled_at": "2026-12-17T16:48:11.033045+00:00"
}
```

---

## Scoring Rule and Rationale

Once all 8 hard rules from `ASSIGNMENT.md` pass, every valid `(driver, truck)` candidate is scored using penalty minimization (`score = 100.0 - total_penalty`; higher score wins):

$$\text{total\_penalty} = \text{capacity\_waste} + \text{gear\_penalties} + \text{skill\_penalties} + \text{rating\_penalty} + \text{hours\_penalty} + \text{distance\_penalty}$$

| Component | Formula / Weight | Why |
|---|---|---|
| **Truck right-sizing** | `40.0 * 0.5 * ((cap_kg - weight)/cap_kg + (cap_m3 - vol)/cap_m3)` | Prevents wasting a `20ft` or `14ft` truck on a small parcel when a `mini` or `lcv` fits cleanly. |
| **Preserve refrigerated trucks** | `+20.0` if `not order.temp_controlled` and `truck.refrigerated` | Keeps scarce reefers free for cold-chain cargo. |
| **Preserve hazmat trucks** | `+12.0` if `not order.hazmat` and `truck.hazmat_approved` | Keeps hazmat-approved vehicles available for hazmat shipments. |
| **Preserve hazmat drivers** | `+18.0` if `not order.hazmat` and `driver.hazmat_certified` | Avoids tying up hazmat-certified drivers on routine deliveries. |
| **Preserve HMV drivers** | `+10.0` if `truck.gvw_kg <= 7500` and `driver.licence_class == "HMV"` | Saves heavy-vehicle drivers for `20ft` (`12,000 kg`) and `reefer_hv` (`11,000 kg`) trucks. |
| **Driver rating (priority-aware)** | `15.0 * (5.0 - rating)` for `express`; `2.0 * (5.0 - rating)` for `standard` | Gives `express` orders the highest-rated eligible driver while letting `standard` orders preserve scarce qualifications. |
| **Shift hour balancing** | `0.5 * hours_driven_today` | Gently spreads daily driving load across available drivers. |
| **Depot proximity** | `0.1 * depot_to_pickup_km` | Prefers closer depots to reduce deadhead distance and travel time. |
| **Tie-breaker** | Lowest `(driver_id, truck_id)` | Guarantees deterministic, reproducible assignments. |

---

## Real-World Behaviour & Assumptions (Part C)

1. **Repeated Calls (Idempotency)**: `FleetStore` stores the canonical JSON payload of each active/completed order keyed by `order_id`. Retrying `POST /orders/route` with the identical payload returns `200 OK` with `"idempotent_replay": true` and makes no second reservation. Sending a conflicting payload for an already `assigned` or `completed` `order_id` returns `409 Conflict`. Cancelled orders may be re-routed cleanly.
2. **Concurrent Requests**: All fleet reads/allocations and lifecycle mutations execute inside a single `threading.RLock()` backed by SQLite `BEGIN IMMEDIATE` transactions (`app/store.py`), preventing double-booking under concurrent HTTP calls.
3. **Batch Processing Order**: `POST /orders/route-batch` processes orders in priority order:
   1. `express` before `standard`
   2. Most constrained equipment first (`temp_controlled + hazmat` -> `temp_controlled` -> `hazmat` -> standard)
   3. Heavier and larger orders first (`weight_kg` desc, `volume_m3` desc) so small parcels do not starve heavy shipments of scarce `HMV` drivers or large trucks
   4. Original batch position on ties
   Results are returned aligned with the caller's input list while `processing_order` records the exact execution order.
4. **Bad Input**: Strict Pydantic schemas (`app/models.py`) enforce positive `weight_kg` and `volume_m3`, finite coordinates (`[-90, 90]`, `[-180, 180]`, rejecting `NaN`/`Inf`), strict JSON booleans, non-empty IDs, and valid `priority` (`express` / `standard`), returning `422` without server errors.
5. **Untrusted CSV Data**: `app/data_loader.py` validates required headers (raising `CsvSchemaError` if missing), skips and logs malformed or out-of-range rows without crashing startup, and deduplicates IDs by keeping the first valid row. Inspection of `data/orders.csv` surfaced `O0020` (`volume_m3=39.7` > `38.0` max), `O0026` (`weight_kg=9000` > `7000` max), `O0027` (BOM `temp_controlled + hazmat` with zero hazmat-certified drivers at BOM), `O0028` (`weight_kg=0`), `O0029` (~1,250 km exceeding 9h), and duplicate `O0001`.
6. **Service Restarts**: Fleet state, active assignments, updated driver hours, and idempotency records are persisted in SQLite (`routing_state.db`), surviving process restarts cleanly.
7. **Key Assumptions**:
   - `data/orders.csv` contains sample orders for testing rather than pre-assigned orders at startup.
   - `POST /assignments/{order_id}/complete` frees **both** the truck and driver from the open assignment and adds `estimated_hours` to the driver's `hours_driven_today`.
   - Straight-line haversine distances (`R = 6,371 km`) are used for all distance and duration calculations per `docs/DATA_DICTIONARY.md`.

---

## What We Would Do Next With More Time

- **Multi-instance database**: Migrate `FleetStore` from SQLite to PostgreSQL with row-level locking (`SELECT ... FOR UPDATE`) and Alembic migrations to support horizontally scaled API replicas.
- **Real road-network routing**: Replace straight-line haversine estimates with a road-distance/ETA engine (e.g., OSRM), traffic-aware speed profiles, and multi-stop vehicle routing (VRP) consolidation.
- **Shift lifecycle automation**: Add scheduled daily reset jobs for `hours_driven_today`, driver break enforcement, and return-to-depot tracking after delivery completion.
- **Production observability & security**: Add API authentication/rate limiting, structured JSON logging, Prometheus metrics (routing latency, rejection rule counts, fleet utilization), and webhook callbacks for asynchronous batch jobs.

---

Aniket Atole
UID 2023300006
aniketatole20@gmail.com
