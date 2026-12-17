"""Unit tests for hard routing rules, soft scoring, and rejection diagnostics."""

import pytest

from app.config import DATA_DIR, DEPOT_COORDINATES
from app.data_loader import load_drivers_csv, load_orders_csv, load_trucks_csv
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
from app.routing import (
    HardRule,
    RoutingBlocked,
    RoutingMatch,
    evaluate_pair,
    find_best_assignment,
)


def _make_driver(**overrides: object) -> Driver:
    data = {
        "driver_id": "D100",
        "name": "Test Driver",
        "licence_class": LicenceClass.LMV,
        "hazmat_certified": False,
        "depot": Depot.DEL,
        "hours_driven_today": 1.0,
        "on_duty": True,
        "rating": 4.2,
        "assigned_order_id": None,
    }
    data.update(overrides)
    return Driver(**data)  # type: ignore[arg-type]


def _make_truck(**overrides: object) -> Truck:
    data = {
        "truck_id": "T100",
        "type": TruckType.LCV,
        "capacity_kg": 2000.0,
        "capacity_m3": 12.0,
        "gvw_kg": 4500.0,
        "refrigerated": False,
        "hazmat_approved": False,
        "depot": Depot.DEL,
        "status": TruckStatus.AVAILABLE,
        "assigned_order_id": None,
    }
    data.update(overrides)
    return Truck(**data)  # type: ignore[arg-type]


def _make_order(**overrides: object) -> OrderRequest:
    del_lat, del_lon = DEPOT_COORDINATES["DEL"]
    data = {
        "order_id": "O9001",
        "customer": "Customer Test",
        "pickup_lat": del_lat,
        "pickup_lon": del_lon,
        "drop_lat": del_lat + 0.05,
        "drop_lon": del_lon + 0.05,
        "weight_kg": 500.0,
        "volume_m3": 2.0,
        "temp_controlled": False,
        "hazmat": False,
        "priority": Priority.STANDARD,
    }
    data.update(overrides)
    return OrderRequest(**data)  # type: ignore[arg-type]


# ---- Hard Rules 1 through 8 ----


def test_rule_1_blocks_unavailable_or_assigned_resources() -> None:
    """Off-duty/assigned drivers and maintenance/assigned trucks fail Rule 1."""
    order = _make_order()
    bad_combos = [
        (_make_driver(on_duty=False), _make_truck()),
        (_make_driver(assigned_order_id="O001"), _make_truck()),
        (_make_driver(), _make_truck(status=TruckStatus.MAINTENANCE)),
        (_make_driver(), _make_truck(assigned_order_id="O002")),
    ]
    for driver, truck in bad_combos:
        result = find_best_assignment(order, [driver], [truck])
        assert isinstance(result, RoutingBlocked)
        assert [v.rule for v in result.blocking_reasons] == [HardRule.AVAILABILITY]


def test_rule_2_blocks_weight_or_volume_overflow() -> None:
    """Truck must satisfy BOTH capacity_kg and capacity_m3."""
    driver = _make_driver()
    truck = _make_truck(capacity_kg=1000.0, capacity_m3=5.0)

    heavy_order = _make_order(weight_kg=1001.0, volume_m3=2.0)
    res_heavy = find_best_assignment(heavy_order, [driver], [truck])
    assert isinstance(res_heavy, RoutingBlocked)
    assert res_heavy.blocking_reasons[0].rule == HardRule.CAPACITY

    bulky_order = _make_order(weight_kg=500.0, volume_m3=5.1)
    res_bulky = find_best_assignment(bulky_order, [driver], [truck])
    assert isinstance(res_bulky, RoutingBlocked)
    assert res_bulky.blocking_reasons[0].rule == HardRule.CAPACITY


def test_rule_3_requires_refrigerated_truck_for_temp_controlled() -> None:
    """Temp-controlled orders fail Rule 3 when no refrigerated truck is available."""
    order = _make_order(temp_controlled=True)
    result = find_best_assignment(
        order,
        [_make_driver()],
        [_make_truck(refrigerated=False)],
    )
    assert isinstance(result, RoutingBlocked)
    assert result.blocking_reasons[0].rule == HardRule.TEMP_CONTROLLED


def test_rule_4_requires_both_hazmat_truck_and_certified_driver() -> None:
    """Hazmat orders require both hazmat_approved truck and hazmat_certified driver."""
    order = _make_order(hazmat=True)

    # Certified driver + non-hazmat truck
    res1 = find_best_assignment(
        order,
        [_make_driver(hazmat_certified=True)],
        [_make_truck(hazmat_approved=False)],
    )
    assert isinstance(res1, RoutingBlocked)
    assert res1.blocking_reasons[0].rule == HardRule.HAZMAT

    # Non-certified driver + hazmat truck
    res2 = find_best_assignment(
        order,
        [_make_driver(hazmat_certified=False)],
        [_make_truck(hazmat_approved=True)],
    )
    assert isinstance(res2, RoutingBlocked)
    assert res2.blocking_reasons[0].rule == HardRule.HAZMAT

    # Both hazmat-ready -> succeeds
    res3 = find_best_assignment(
        order,
        [_make_driver(hazmat_certified=True)],
        [_make_truck(hazmat_approved=True)],
    )
    assert isinstance(res3, RoutingMatch)


def test_rule_5_hmv_required_strictly_above_7500_kg_gvw() -> None:
    """GVW > 7500 kg requires HMV; GVW <= 7500 kg allows LMV."""
    order = _make_order()
    lmv_driver = _make_driver(licence_class=LicenceClass.LMV)

    heavy_truck = _make_truck(
        type=TruckType.FT20,
        capacity_kg=7000.0,
        capacity_m3=38.0,
        gvw_kg=7501.0,
    )
    blocked = find_best_assignment(order, [lmv_driver], [heavy_truck])
    assert isinstance(blocked, RoutingBlocked)
    assert blocked.blocking_reasons[0].rule == HardRule.HMV_LICENCE

    boundary_truck = _make_truck(
        type=TruckType.REEFER,
        capacity_kg=3000.0,
        capacity_m3=18.0,
        gvw_kg=7500.0,
    )
    allowed = find_best_assignment(order, [lmv_driver], [boundary_truck])
    assert isinstance(allowed, RoutingMatch)


def test_rule_6_same_depot_enforced() -> None:
    """Driver and truck at different depots fail Rule 6."""
    order = _make_order()
    del_driver = _make_driver(depot=Depot.DEL)
    bom_truck = _make_truck(depot=Depot.BOM)

    violations, trip = evaluate_pair(del_driver, bom_truck, order)
    assert trip is None
    assert any(v.rule == HardRule.SAME_DEPOT for v in violations)

    # Fleet with DEL truck only and BOM driver only: DEL cannot pair, BOM is >100km.
    del_truck = _make_truck(depot=Depot.DEL)
    blocked = find_best_assignment(order, [_make_driver(depot=Depot.BOM)], [del_truck])
    assert isinstance(blocked, RoutingBlocked)
    assert any(v.rule == HardRule.SAME_DEPOT for v in blocked.blocking_reasons)


def test_rule_7_driving_hours_limit_and_exact_9h_boundary() -> None:
    """Projected hours > 9.0 fail Rule 7; exactly 9.0h (8.5h + 0.5h handling) passes."""
    del_lat, del_lon = DEPOT_COORDINATES["DEL"]
    zero_dist_order = _make_order(
        pickup_lat=del_lat,
        pickup_lon=del_lon,
        drop_lat=del_lat,
        drop_lon=del_lon,
    )
    driver_85 = _make_driver(hours_driven_today=8.5)
    truck = _make_truck()

    at_limit = find_best_assignment(zero_dist_order, [driver_85], [truck])
    assert isinstance(at_limit, RoutingMatch)
    assert at_limit.estimated_hours == 0.5

    longer_order = _make_order(
        pickup_lat=del_lat,
        pickup_lon=del_lon,
        drop_lat=del_lat + 0.1,
        drop_lon=del_lon,
    )
    over_limit = find_best_assignment(longer_order, [driver_85], [truck])
    assert isinstance(over_limit, RoutingBlocked)
    assert over_limit.blocking_reasons[0].rule == HardRule.DRIVING_HOURS


def test_rule_8_blocks_pickup_beyond_100_km() -> None:
    """Pickup more than 100 km from every depot fails Rule 8."""
    # Midpoint far from DEL/BOM/BLR/HYD (e.g. Nagpur area ~21.15, 79.08)
    far_order = _make_order(
        pickup_lat=21.1458,
        pickup_lon=79.0882,
        drop_lat=21.20,
        drop_lon=79.10,
    )
    result = find_best_assignment(far_order, [_make_driver()], [_make_truck()])
    assert isinstance(result, RoutingBlocked)
    assert [v.rule for v in result.blocking_reasons] == [HardRule.PICKUP_RADIUS]


# ---- Soft Scoring Preferences ----


def test_scoring_prefers_small_truck_over_large_truck_for_small_parcel() -> None:
    """Small non-special order selects mini over 20ft truck."""
    order = _make_order(weight_kg=250.0, volume_m3=1.2)
    hmv_driver = _make_driver(driver_id="D001", licence_class=LicenceClass.HMV)
    mini = _make_truck(
        truck_id="T_MINI",
        type=TruckType.MINI,
        capacity_kg=750.0,
        capacity_m3=4.0,
        gvw_kg=1800.0,
    )
    large = _make_truck(
        truck_id="T_20FT",
        type=TruckType.FT20,
        capacity_kg=7000.0,
        capacity_m3=38.0,
        gvw_kg=12000.0,
        hazmat_approved=True,
    )

    match = find_best_assignment(order, [hmv_driver], [large, mini])
    assert isinstance(match, RoutingMatch)
    assert match.truck.truck_id == "T_MINI"


def test_scoring_avoids_wasting_hazmat_certified_driver_and_reefer_truck() -> None:
    """Non-hazmat, dry order avoids hazmat-certified driver and refrigerated truck."""
    order = _make_order(weight_kg=1500.0, volume_m3=8.0, temp_controlled=False, hazmat=False)
    hazmat_driver = _make_driver(driver_id="D_HAZ", hazmat_certified=True, rating=4.5)
    normal_driver = _make_driver(driver_id="D_STD", hazmat_certified=False, rating=4.5)
    reefer_truck = _make_truck(
        truck_id="T_REEF",
        type=TruckType.REEFER,
        capacity_kg=3000.0,
        capacity_m3=18.0,
        gvw_kg=7400.0,
        refrigerated=True,
    )
    lcv_truck = _make_truck(
        truck_id="T_LCV",
        type=TruckType.LCV,
        capacity_kg=2000.0,
        capacity_m3=12.0,
        gvw_kg=4500.0,
        refrigerated=False,
    )

    match = find_best_assignment(
        order,
        [hazmat_driver, normal_driver],
        [reefer_truck, lcv_truck],
    )
    assert isinstance(match, RoutingMatch)
    assert match.driver.driver_id == "D_STD"
    assert match.truck.truck_id == "T_LCV"


def test_scoring_prefers_highest_rated_driver_for_express_orders() -> None:
    """Express priority picks the higher-rated eligible driver."""
    order = _make_order(priority=Priority.EXPRESS)
    avg_driver = _make_driver(driver_id="D_AVG", rating=3.6, hours_driven_today=0.0)
    top_driver = _make_driver(driver_id="D_TOP", rating=4.9, hours_driven_today=2.0)

    match = find_best_assignment(order, [avg_driver, top_driver], [_make_truck()])
    assert isinstance(match, RoutingMatch)
    assert match.driver.driver_id == "D_TOP"
    assert "express" in match.reason.lower()


def test_scoring_breaks_ties_deterministically_by_driver_and_truck_id() -> None:
    """Identical candidates break ties by lowest (driver_id, truck_id)."""
    order = _make_order()
    d2 = _make_driver(driver_id="D002")
    d1 = _make_driver(driver_id="D001")
    t2 = _make_truck(truck_id="T002")
    t1 = _make_truck(truck_id="T001")

    match = find_best_assignment(order, [d2, d1], [t2, t1])
    assert isinstance(match, RoutingMatch)
    assert match.driver.driver_id == "D001"
    assert match.truck.truck_id == "T001"
    assert match.valid_candidate_count == 4


# ---- Real Sample CSV Fleet Integration ----


def test_sample_fleet_handles_awkward_orders_from_orders_csv() -> None:
    """Verify routing engine outcomes on awkward sample orders from data/orders.csv."""
    drivers = load_drivers_csv(DATA_DIR / "drivers.csv").items
    trucks = load_trucks_csv(DATA_DIR / "trucks.csv").items
    orders = {o.order_id: o for o in load_orders_csv(DATA_DIR / "orders.csv").items}

    # O0001 (BOM, 2704kg, 17.0m3, temp_controlled=True) -> valid reefer T015
    o1 = find_best_assignment(orders["O0001"], drivers, trucks)
    assert isinstance(o1, RoutingMatch)
    assert o1.depot == Depot.BOM
    assert o1.truck.truck_id == "T015"
    assert o1.truck.refrigerated is True

    # O0020 (DEL, 6100kg, 39.7m3) -> volume exceeds 20ft max 38.0 m3
    o20 = find_best_assignment(orders["O0020"], drivers, trucks)
    assert isinstance(o20, RoutingBlocked)
    assert any(v.rule == HardRule.CAPACITY for v in o20.blocking_reasons)

    # O0026 (DEL, 9000kg) -> weight exceeds max 7000 kg
    o26 = find_best_assignment(orders["O0026"], drivers, trucks)
    assert isinstance(o26, RoutingBlocked)
    assert any(v.rule == HardRule.CAPACITY for v in o26.blocking_reasons)

    # O0027 (BOM, temp_controlled=True, hazmat=True) -> no hazmat driver at BOM
    o27 = find_best_assignment(orders["O0027"], drivers, trucks)
    assert isinstance(o27, RoutingBlocked)
    assert any(v.rule == HardRule.HAZMAT for v in o27.blocking_reasons)

    # O0029 (HYD -> DEL ~1,250 km) -> exceeds 9h daily limit
    o29 = find_best_assignment(orders["O0029"], drivers, trucks)
    assert isinstance(o29, RoutingBlocked)
    assert any(v.rule == HardRule.DRIVING_HOURS for v in o29.blocking_reasons)
