"""Core order routing engine: 8 hard rules, soft scoring, and rejection diagnostics."""

from collections.abc import Sequence
from enum import Enum

from pydantic import BaseModel

from app.config import (
    HEAVY_GVW_THRESHOLD_KG,
    MAX_DAILY_DRIVING_HOURS,
    MAX_PICKUP_DISTANCE_KM,
)
from app.geo import TripEstimate, estimate_trip
from app.models import Depot, Driver, LicenceClass, OrderRequest, Priority, Truck, TruckStatus

_FLOAT_TOLERANCE = 1e-9

# Soft-scoring weights (lower penalty = better match).
WEIGHT_CAPACITY_WASTE = 40.0
PENALTY_UNUSED_REEFER_TRUCK = 20.0
PENALTY_UNUSED_HAZMAT_TRUCK = 12.0
PENALTY_UNUSED_HAZMAT_DRIVER = 18.0
PENALTY_UNUSED_HMV_DRIVER = 10.0
WEIGHT_RATING_EXPRESS = 15.0
WEIGHT_RATING_STANDARD = 2.0
WEIGHT_HOURS_DRIVEN = 0.5
WEIGHT_PICKUP_DISTANCE = 0.1


class HardRule(str, Enum):
    """Identifiers for the 8 hard routing rules in ASSIGNMENT.md Part A."""

    AVAILABILITY = "rule_1_availability"
    CAPACITY = "rule_2_capacity"
    TEMP_CONTROLLED = "rule_3_temp_controlled"
    HAZMAT = "rule_4_hazmat"
    HMV_LICENCE = "rule_5_hmv_licence"
    SAME_DEPOT = "rule_6_same_depot"
    DRIVING_HOURS = "rule_7_driving_hours"
    PICKUP_RADIUS = "rule_8_pickup_radius"


class RuleViolation(BaseModel):
    """A specific hard rule failure and human-readable explanation."""

    rule: HardRule
    reason: str


class ScoreBreakdown(BaseModel):
    """Transparent scoring breakdown for a valid (driver, truck) pair."""

    score: float
    total_penalty: float
    capacity_waste_penalty: float
    unused_reefer_penalty: float
    unused_hazmat_truck_penalty: float
    unused_hazmat_driver_penalty: float
    unused_hmv_penalty: float
    driver_rating_penalty: float
    driver_hours_penalty: float
    pickup_distance_penalty: float


class RoutingMatch(BaseModel):
    """Successful routing decision with chosen driver, truck, metrics, and explanation."""

    driver: Driver
    truck: Truck
    depot: Depot
    depot_to_pickup_km: float
    pickup_to_drop_km: float
    total_distance_km: float
    estimated_hours: float
    score: float
    score_breakdown: ScoreBreakdown
    reason: str
    valid_candidate_count: int


class RoutingBlocked(BaseModel):
    """Structured explanation when no valid (driver, truck) pair can serve an order."""

    order_id: str
    message: str
    blocking_reasons: list[RuleViolation]


def _trip_for_depot(
    depot: Depot,
    order: OrderRequest,
    cache: dict[Depot, TripEstimate] | None = None,
) -> TripEstimate:
    """Compute or retrieve a cached TripEstimate for a depot and order."""
    if cache is not None and depot in cache:
        return cache[depot]
    trip = estimate_trip(
        depot,
        order.pickup_lat,
        order.pickup_lon,
        order.drop_lat,
        order.drop_lon,
    )
    if cache is not None:
        cache[depot] = trip
    return trip


def evaluate_pair(
    driver: Driver,
    truck: Truck,
    order: OrderRequest,
    depot_trip_cache: dict[Depot, TripEstimate] | None = None,
) -> tuple[list[RuleViolation], TripEstimate | None]:
    """Evaluate all 8 hard routing rules for a single (driver, truck) candidate pair."""
    violations: list[RuleViolation] = []

    # Rule 1: Truck available & Driver on_duty, neither assigned to another open order.
    avail_issues: list[str] = []
    if truck.status != TruckStatus.AVAILABLE:
        avail_issues.append(f"truck {truck.truck_id} status is {truck.status.value}")
    elif truck.assigned_order_id is not None:
        avail_issues.append(
            f"truck {truck.truck_id} is assigned to order {truck.assigned_order_id}"
        )
    if not driver.on_duty:
        avail_issues.append(f"driver {driver.driver_id} is off duty")
    elif driver.assigned_order_id is not None:
        avail_issues.append(
            f"driver {driver.driver_id} is assigned to order {driver.assigned_order_id}"
        )
    if avail_issues:
        violations.append(
            RuleViolation(rule=HardRule.AVAILABILITY, reason="; ".join(avail_issues))
        )

    # Rule 2: Truck capacity >= order weight and volume.
    cap_issues: list[str] = []
    if truck.capacity_kg < order.weight_kg:
        cap_issues.append(
            f"weight {order.weight_kg:g} kg exceeds truck {truck.truck_id} capacity {truck.capacity_kg:g} kg"
        )
    if truck.capacity_m3 < order.volume_m3:
        cap_issues.append(
            f"volume {order.volume_m3:g} m3 exceeds truck {truck.truck_id} capacity {truck.capacity_m3:g} m3"
        )
    if cap_issues:
        violations.append(
            RuleViolation(rule=HardRule.CAPACITY, reason="; ".join(cap_issues))
        )

    # Rule 3: Temp-controlled order requires refrigerated truck.
    if order.temp_controlled and not truck.refrigerated:
        violations.append(
            RuleViolation(
                rule=HardRule.TEMP_CONTROLLED,
                reason=f"order requires refrigeration but truck {truck.truck_id} ({truck.type.value}) is not refrigerated",
            )
        )

    # Rule 4: Hazmat order requires hazmat-approved truck AND hazmat-certified driver.
    if order.hazmat:
        hazmat_issues: list[str] = []
        if not truck.hazmat_approved:
            hazmat_issues.append(f"truck {truck.truck_id} is not hazmat-approved")
        if not driver.hazmat_certified:
            hazmat_issues.append(f"driver {driver.driver_id} is not hazmat-certified")
        if hazmat_issues:
            violations.append(
                RuleViolation(rule=HardRule.HAZMAT, reason="; ".join(hazmat_issues))
            )

    # Rule 5: Truck GVW > 7,500 kg requires HMV licence.
    if truck.gvw_kg > HEAVY_GVW_THRESHOLD_KG and driver.licence_class != LicenceClass.HMV:
        violations.append(
            RuleViolation(
                rule=HardRule.HMV_LICENCE,
                reason=(
                    f"truck {truck.truck_id} GVW {truck.gvw_kg:g} kg > {HEAVY_GVW_THRESHOLD_KG} kg "
                    f"requires HMV licence (driver {driver.driver_id} holds {driver.licence_class.value})"
                ),
            )
        )

    # Rule 6: Driver and truck must be at the same depot.
    if driver.depot != truck.depot:
        violations.append(
            RuleViolation(
                rule=HardRule.SAME_DEPOT,
                reason=(
                    f"driver {driver.driver_id} is at {driver.depot.value} "
                    f"while truck {truck.truck_id} is at {truck.depot.value}"
                ),
            )
        )
        return violations, None

    trip = _trip_for_depot(truck.depot, order, depot_trip_cache)

    # Rule 8: Pickup must be within 100 km of the depot.
    if trip.depot_to_pickup_km > MAX_PICKUP_DISTANCE_KM + _FLOAT_TOLERANCE:
        violations.append(
            RuleViolation(
                rule=HardRule.PICKUP_RADIUS,
                reason=(
                    f"pickup is {trip.depot_to_pickup_km:.1f} km from depot {truck.depot.value} "
                    f"(limit {MAX_PICKUP_DISTANCE_KM:g} km)"
                ),
            )
        )

    # Rule 7: Driver hours_driven_today + trip estimate <= 9 hours.
    projected_hours = driver.hours_driven_today + trip.estimated_hours
    if projected_hours > MAX_DAILY_DRIVING_HOURS + _FLOAT_TOLERANCE:
        violations.append(
            RuleViolation(
                rule=HardRule.DRIVING_HOURS,
                reason=(
                    f"driver {driver.driver_id} would reach {projected_hours:.2f}h "
                    f"({driver.hours_driven_today:g}h driven + {trip.estimated_hours:.2f}h trip > "
                    f"{MAX_DAILY_DRIVING_HOURS:g}h limit)"
                ),
            )
        )

    return violations, trip


def score_pair(
    driver: Driver,
    truck: Truck,
    order: OrderRequest,
    trip: TripEstimate,
) -> ScoreBreakdown:
    """Compute soft-scoring penalties and overall utility score for a valid pair."""
    weight_waste = (truck.capacity_kg - order.weight_kg) / truck.capacity_kg
    volume_waste = (truck.capacity_m3 - order.volume_m3) / truck.capacity_m3
    capacity_waste_penalty = WEIGHT_CAPACITY_WASTE * 0.5 * (weight_waste + volume_waste)

    unused_reefer_penalty = (
        PENALTY_UNUSED_REEFER_TRUCK
        if (not order.temp_controlled and truck.refrigerated)
        else 0.0
    )
    unused_hazmat_truck_penalty = (
        PENALTY_UNUSED_HAZMAT_TRUCK
        if (not order.hazmat and truck.hazmat_approved)
        else 0.0
    )
    unused_hazmat_driver_penalty = (
        PENALTY_UNUSED_HAZMAT_DRIVER
        if (not order.hazmat and driver.hazmat_certified)
        else 0.0
    )
    unused_hmv_penalty = (
        PENALTY_UNUSED_HMV_DRIVER
        if (
            truck.gvw_kg <= HEAVY_GVW_THRESHOLD_KG
            and driver.licence_class == LicenceClass.HMV
        )
        else 0.0
    )

    rating_weight = (
        WEIGHT_RATING_EXPRESS
        if order.priority == Priority.EXPRESS
        else WEIGHT_RATING_STANDARD
    )
    driver_rating_penalty = rating_weight * (5.0 - driver.rating)
    driver_hours_penalty = WEIGHT_HOURS_DRIVEN * driver.hours_driven_today
    pickup_distance_penalty = WEIGHT_PICKUP_DISTANCE * trip.depot_to_pickup_km

    total_penalty = (
        capacity_waste_penalty
        + unused_reefer_penalty
        + unused_hazmat_truck_penalty
        + unused_hazmat_driver_penalty
        + unused_hmv_penalty
        + driver_rating_penalty
        + driver_hours_penalty
        + pickup_distance_penalty
    )
    score = 100.0 - total_penalty

    return ScoreBreakdown(
        score=round(score, 4),
        total_penalty=round(total_penalty, 4),
        capacity_waste_penalty=round(capacity_waste_penalty, 4),
        unused_reefer_penalty=round(unused_reefer_penalty, 4),
        unused_hazmat_truck_penalty=round(unused_hazmat_truck_penalty, 4),
        unused_hazmat_driver_penalty=round(unused_hazmat_driver_penalty, 4),
        unused_hmv_penalty=round(unused_hmv_penalty, 4),
        driver_rating_penalty=round(driver_rating_penalty, 4),
        driver_hours_penalty=round(driver_hours_penalty, 4),
        pickup_distance_penalty=round(pickup_distance_penalty, 4),
    )


def build_selection_reason(
    driver: Driver,
    truck: Truck,
    order: OrderRequest,
    trip: TripEstimate,
    valid_count: int,
) -> str:
    """Build a concise, factual explanation of why the winning (driver, truck) was selected."""
    weight_pct = round((order.weight_kg / truck.capacity_kg) * 100)
    volume_pct = round((order.volume_m3 / truck.capacity_m3) * 100)

    truck_notes = [f"{truck.type.value} truck {truck.truck_id} ({weight_pct}% weight, {volume_pct}% volume used)"]
    if order.temp_controlled:
        truck_notes.append("refrigerated as required")
    elif not truck.refrigerated:
        truck_notes.append("preserving refrigerated fleet")

    if order.hazmat:
        truck_notes.append("hazmat-approved")
    elif not truck.hazmat_approved:
        truck_notes.append("preserving hazmat trucks")

    driver_notes = [
        f"driver {driver.driver_id} ({driver.name}, rating {driver.rating:.1f}/5.0, "
        f"{driver.hours_driven_today:g}h driven today)"
    ]
    if order.priority == Priority.EXPRESS:
        driver_notes.append("prioritized rating for express delivery")
    if truck.gvw_kg > HEAVY_GVW_THRESHOLD_KG:
        driver_notes.append(f"HMV-licensed for {truck.gvw_kg:g} kg GVW")
    elif driver.licence_class == LicenceClass.LMV:
        driver_notes.append("preserving HMV drivers")
    if order.hazmat:
        driver_notes.append("hazmat-certified")
    elif not driver.hazmat_certified:
        driver_notes.append("preserving hazmat-certified drivers")

    return (
        f"Dispatched from {truck.depot.value} ({trip.depot_to_pickup_km:.1f} km to pickup, "
        f"{trip.estimated_hours:.2f}h est. trip) out of {valid_count} valid pair(s): "
        f"selected {'; '.join(truck_notes)} with {'; '.join(driver_notes)}."
    )


def _summarize_rejections(
    order: OrderRequest,
    in_range_depots: list[Depot],
    depot_trips: dict[Depot, TripEstimate],
    drivers: Sequence[Driver],
    trucks: Sequence[Truck],
    pair_failures: list[list[RuleViolation]],
) -> RoutingBlocked:
    """Distill pair-level and fleet-level rule failures into clear blocking reasons."""
    if not in_range_depots:
        nearest_depot, nearest_trip = min(
            depot_trips.items(),
            key=lambda item: item[1].depot_to_pickup_km,
        )
        violation = RuleViolation(
            rule=HardRule.PICKUP_RADIUS,
            reason=(
                f"Pickup is outside the {MAX_PICKUP_DISTANCE_KM:g} km radius of all depots "
                f"(nearest is {nearest_depot.value} at {nearest_trip.depot_to_pickup_km:.1f} km)."
            ),
        )
        return RoutingBlocked(
            order_id=order.order_id,
            message=f"Order {order.order_id} cannot be routed: {violation.reason}",
            blocking_reasons=[violation],
        )

    reasons_by_rule: dict[HardRule, str] = {}
    depot_labels = ", ".join(d.value for d in in_range_depots)

    # Check structural depot-level mismatches first (Rule 6: same depot).
    for depot in in_range_depots:
        depot_drivers = [d for d in drivers if d.depot == depot]
        depot_trucks = [t for t in trucks if t.depot == depot]
        if not depot_drivers or not depot_trucks:
            reasons_by_rule.setdefault(
                HardRule.SAME_DEPOT,
                (
                    f"In-range depot {depot.value} lacks a matching driver+truck pair at the same depot "
                    f"({len(depot_drivers)} driver(s), {len(depot_trucks)} truck(s))."
                ),
            )

    in_range_trucks = [t for t in trucks if t.depot in in_range_depots]
    in_range_drivers = [d for d in drivers if d.depot in in_range_depots]

    # Universal truck bottlenecks across in-range depots.
    if in_range_trucks:
        if not any(
            t.capacity_kg >= order.weight_kg and t.capacity_m3 >= order.volume_m3
            for t in in_range_trucks
        ):
            max_kg = max(t.capacity_kg for t in in_range_trucks)
            max_m3 = max(t.capacity_m3 for t in in_range_trucks)
            reasons_by_rule[HardRule.CAPACITY] = (
                f"Order ({order.weight_kg:g} kg, {order.volume_m3:g} m3) exceeds capacity of every truck "
                f"at eligible depot(s) {depot_labels} (max available: {max_kg:g} kg, {max_m3:g} m3)."
            )
        if order.temp_controlled and not any(t.refrigerated for t in in_range_trucks):
            reasons_by_rule[HardRule.TEMP_CONTROLLED] = (
                f"Order requires refrigeration, but no truck at {depot_labels} is refrigerated."
            )
        if order.hazmat and not any(t.hazmat_approved for t in in_range_trucks):
            reasons_by_rule[HardRule.HAZMAT] = (
                f"Order is hazmat, but no truck at {depot_labels} is hazmat-approved."
            )
        if not any(t.is_available for t in in_range_trucks):
            reasons_by_rule[HardRule.AVAILABILITY] = (
                f"No truck at eligible depot(s) {depot_labels} is currently available."
            )

    # Universal driver bottlenecks across in-range depots.
    if in_range_drivers:
        if order.hazmat and not any(d.hazmat_certified for d in in_range_drivers):
            existing = reasons_by_rule.get(HardRule.HAZMAT)
            driver_msg = f"Order is hazmat, but no driver at {depot_labels} is hazmat-certified."
            reasons_by_rule[HardRule.HAZMAT] = (
                f"{existing} {driver_msg}" if existing else driver_msg
            )
        if not any(d.is_available for d in in_range_drivers):
            existing = reasons_by_rule.get(HardRule.AVAILABILITY)
            driver_msg = f"No driver at eligible depot(s) {depot_labels} is currently on duty and free."
            reasons_by_rule[HardRule.AVAILABILITY] = (
                f"{existing} {driver_msg}" if existing else driver_msg
            )
        if not any(
            d.hours_driven_today + depot_trips[d.depot].estimated_hours
            <= MAX_DAILY_DRIVING_HOURS + _FLOAT_TOLERANCE
            for d in in_range_drivers
        ):
            min_projected = min(
                d.hours_driven_today + depot_trips[d.depot].estimated_hours
                for d in in_range_drivers
            )
            reasons_by_rule[HardRule.DRIVING_HOURS] = (
                f"Trip exceeds the {MAX_DAILY_DRIVING_HOURS:g}h daily driving limit for every driver at "
                f"{depot_labels} (lowest projected total: {min_projected:.2f}h)."
            )

    # Include rules from closest-to-feasible pairs (fewest failures) so interaction rules
    # such as HMV licence (Rule 5) or combined availability+capability blockers always surface.
    if pair_failures:
        min_failure_count = min(len(v) for v in pair_failures)
        for violations in pair_failures:
            if len(violations) == min_failure_count:
                for v in violations:
                    reasons_by_rule.setdefault(v.rule, v.reason)

    ordered_rules = [rule for rule in HardRule if rule in reasons_by_rule]
    blocking_reasons = [
        RuleViolation(rule=rule, reason=reasons_by_rule[rule]) for rule in ordered_rules
    ]
    summary = "; ".join(v.reason for v in blocking_reasons)
    return RoutingBlocked(
        order_id=order.order_id,
        message=f"Order {order.order_id} cannot be routed: {summary}",
        blocking_reasons=blocking_reasons,
    )


def find_best_assignment(
    order: OrderRequest,
    drivers: Sequence[Driver],
    trucks: Sequence[Truck],
) -> RoutingMatch | RoutingBlocked:
    """Find the highest-scoring valid (driver, truck) pair or explain which rules blocked routing."""
    depot_trips: dict[Depot, TripEstimate] = {
        depot: _trip_for_depot(depot, order) for depot in Depot
    }
    in_range_depots = [
        depot
        for depot, trip in depot_trips.items()
        if trip.depot_to_pickup_km <= MAX_PICKUP_DISTANCE_KM + _FLOAT_TOLERANCE
    ]

    valid_candidates: list[tuple[float, str, str, Driver, Truck, TripEstimate, ScoreBreakdown]] = []
    pair_failures: list[list[RuleViolation]] = []

    for depot in in_range_depots:
        depot_drivers = [d for d in drivers if d.depot == depot]
        depot_trucks = [t for t in trucks if t.depot == depot]
        for driver in depot_drivers:
            for truck in depot_trucks:
                violations, trip = evaluate_pair(driver, truck, order, depot_trips)
                if not violations and trip is not None:
                    breakdown = score_pair(driver, truck, order, trip)
                    valid_candidates.append(
                        (
                            breakdown.total_penalty,
                            driver.driver_id,
                            truck.truck_id,
                            driver,
                            truck,
                            trip,
                            breakdown,
                        )
                    )
                else:
                    pair_failures.append(violations)

    if not valid_candidates:
        return _summarize_rejections(
            order=order,
            in_range_depots=in_range_depots,
            depot_trips=depot_trips,
            drivers=drivers,
            trucks=trucks,
            pair_failures=pair_failures,
        )

    valid_candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    _, _, _, best_driver, best_truck, best_trip, best_breakdown = valid_candidates[0]
    reason = build_selection_reason(
        driver=best_driver,
        truck=best_truck,
        order=order,
        trip=best_trip,
        valid_count=len(valid_candidates),
    )

    return RoutingMatch(
        driver=best_driver,
        truck=best_truck,
        depot=best_truck.depot,
        depot_to_pickup_km=round(best_trip.depot_to_pickup_km, 2),
        pickup_to_drop_km=round(best_trip.pickup_to_drop_km, 2),
        total_distance_km=round(best_trip.total_distance_km, 2),
        estimated_hours=round(best_trip.estimated_hours, 2),
        score=best_breakdown.score,
        score_breakdown=best_breakdown,
        reason=reason,
        valid_candidate_count=len(valid_candidates),
    )
