"""API request and response schemas for the Order Routing API."""

from typing import Literal

from pydantic import BaseModel, Field

from app.models import (
    AssignmentStatus,
    Depot,
    Driver,
    OrderRequest,
    Priority,
    Truck,
    TruckType,
)
from app.routing import RuleViolation


class DriverResponse(Driver):
    """Driver state returned by GET /drivers and routing responses."""

    available: bool

    @classmethod
    def from_driver(cls, driver: Driver) -> "DriverResponse":
        """Build a response DTO including computed availability."""
        return cls(**driver.model_dump(), available=driver.is_available)


class TruckResponse(Truck):
    """Truck state returned by GET /trucks and routing responses."""

    available: bool

    @classmethod
    def from_truck(cls, truck: Truck) -> "TruckResponse":
        """Build a response DTO including computed availability."""
        return cls(**truck.model_dump(), available=truck.is_available)


class AssignmentRecord(BaseModel):
    """Persisted assignment state returned by assignment endpoints."""

    order_id: str
    customer: str
    priority: Priority
    status: AssignmentStatus
    depot: Depot
    driver_id: str
    driver_name: str
    truck_id: str
    truck_type: TruckType
    depot_to_pickup_km: float
    pickup_to_drop_km: float
    distance_km: float
    estimated_hours: float
    score: float
    reason: str
    created_at: str
    completed_at: str | None = None
    cancelled_at: str | None = None


class RouteOrderResponse(BaseModel):
    """Successful response for POST /orders/route."""

    order_id: str
    status: AssignmentStatus
    idempotent_replay: bool = False
    depot: Depot
    driver: DriverResponse
    truck: TruckResponse
    depot_to_pickup_km: float
    pickup_to_drop_km: float
    distance_km: float
    estimated_hours: float
    score: float
    reason: str
    created_at: str


class UnroutableOrderResponse(BaseModel):
    """Structured 422 response when no valid driver and truck pair exists."""

    order_id: str
    status: Literal["unroutable"] = "unroutable"
    message: str
    blocking_reasons: list[RuleViolation]


class BatchRouteRequest(BaseModel):
    """Wrapper object accepted by POST /orders/route-batch."""

    orders: list[OrderRequest] = Field(min_length=1)


class BatchOrderResult(BaseModel):
    """Per-order outcome within a batch routing response."""

    order_id: str
    outcome: Literal["assigned", "idempotent_replay", "unroutable", "conflict"]
    assignment: RouteOrderResponse | None = None
    message: str | None = None
    blocking_reasons: list[RuleViolation] = Field(default_factory=list)


class BatchRouteResponse(BaseModel):
    """Summary and per-order results for POST /orders/route-batch."""

    total: int
    assigned_count: int
    replayed_count: int
    unroutable_count: int
    conflict_count: int
    processing_order: list[str]
    results: list[BatchOrderResult]
