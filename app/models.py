"""Domain models and request validation schemas for the Order Routing API."""

from enum import Enum
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool


def _reject_bool_for_number(value: Any) -> Any:
    """Reject boolean values passed into numeric fields (since bool subclasses int)."""
    if isinstance(value, bool):
        raise ValueError("must be a numeric value, not a boolean")
    return value


FiniteNumber = Annotated[float, BeforeValidator(_reject_bool_for_number)]


class Depot(str, Enum):
    """Valid depot codes defined in docs/DATA_DICTIONARY.md."""

    DEL = "DEL"
    BOM = "BOM"
    BLR = "BLR"
    HYD = "HYD"


class LicenceClass(str, Enum):
    """Driver licence classes."""

    LMV = "LMV"
    HMV = "HMV"


class TruckType(str, Enum):
    """Supported vehicle classes."""

    MINI = "mini"
    LCV = "lcv"
    FT14 = "14ft"
    FT20 = "20ft"
    REEFER = "reefer"
    REEFER_HV = "reefer_hv"


class TruckStatus(str, Enum):
    """Operational status of a truck."""

    AVAILABLE = "available"
    MAINTENANCE = "maintenance"


class Priority(str, Enum):
    """Order priority level."""

    EXPRESS = "express"
    STANDARD = "standard"


class AssignmentStatus(str, Enum):
    """Lifecycle status of an order assignment."""

    ASSIGNED = "assigned"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class Driver(BaseModel):
    """Driver entity and current daily shift state."""

    model_config = ConfigDict(allow_inf_nan=False, str_strip_whitespace=True)

    driver_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    licence_class: LicenceClass
    hazmat_certified: StrictBool
    depot: Depot
    hours_driven_today: FiniteNumber = Field(ge=0.0, le=24.0)
    on_duty: StrictBool
    rating: FiniteNumber = Field(ge=1.0, le=5.0)
    assigned_order_id: str | None = None

    @property
    def is_available(self) -> bool:
        """Return whether the driver is on duty and not currently assigned."""
        return self.on_duty and self.assigned_order_id is None


class Truck(BaseModel):
    """Truck entity and current operational availability."""

    model_config = ConfigDict(allow_inf_nan=False, str_strip_whitespace=True)

    truck_id: str = Field(min_length=1)
    type: TruckType
    capacity_kg: FiniteNumber = Field(gt=0.0)
    capacity_m3: FiniteNumber = Field(gt=0.0)
    gvw_kg: FiniteNumber = Field(gt=0.0)
    refrigerated: StrictBool
    hazmat_approved: StrictBool
    depot: Depot
    status: TruckStatus
    assigned_order_id: str | None = None

    @property
    def is_available(self) -> bool:
        """Return whether the truck is operational and not currently assigned."""
        return self.status == TruckStatus.AVAILABLE and self.assigned_order_id is None


class OrderRequest(BaseModel):
    """Incoming order payload to route."""

    model_config = ConfigDict(allow_inf_nan=False, str_strip_whitespace=True)

    order_id: str = Field(min_length=1)
    customer: str = Field(min_length=1)
    pickup_lat: FiniteNumber = Field(ge=-90.0, le=90.0)
    pickup_lon: FiniteNumber = Field(ge=-180.0, le=180.0)
    drop_lat: FiniteNumber = Field(ge=-90.0, le=90.0)
    drop_lon: FiniteNumber = Field(ge=-180.0, le=180.0)
    weight_kg: FiniteNumber = Field(gt=0.0)
    volume_m3: FiniteNumber = Field(gt=0.0)
    temp_controlled: StrictBool
    hazmat: StrictBool
    priority: Priority
