"""Defensive CSV loaders for fleet and sample order data."""

from collections.abc import Callable
import csv
from dataclasses import dataclass, field
import logging
import math
from pathlib import Path
from typing import Generic, TypeVar

from pydantic import ValidationError

from app.models import Driver, OrderRequest, Truck

logger = logging.getLogger(__name__)

T = TypeVar("T")

DRIVER_COLUMNS: tuple[str, ...] = (
    "driver_id",
    "name",
    "licence_class",
    "hazmat_certified",
    "depot",
    "hours_driven_today",
    "on_duty",
    "rating",
)

TRUCK_COLUMNS: tuple[str, ...] = (
    "truck_id",
    "type",
    "capacity_kg",
    "capacity_m3",
    "gvw_kg",
    "refrigerated",
    "hazmat_approved",
    "depot",
    "status",
)

ORDER_COLUMNS: tuple[str, ...] = (
    "order_id",
    "customer",
    "pickup_lat",
    "pickup_lon",
    "drop_lat",
    "drop_lon",
    "weight_kg",
    "volume_m3",
    "temp_controlled",
    "hazmat",
    "priority",
)


class CsvSchemaError(Exception):
    """Raised when a required CSV file is missing or lacks expected columns."""


@dataclass(frozen=True)
class CsvIssue:
    """Diagnostic record describing a skipped or quarantined CSV row."""

    file_name: str
    row_number: int
    record_id: str | None
    reason: str


@dataclass
class CsvLoadResult(Generic[T]):
    """Parsed valid records alongside any row-level validation warnings."""

    items: list[T] = field(default_factory=list)
    issues: list[CsvIssue] = field(default_factory=list)


def _parse_text(raw: str | None, field_name: str) -> str:
    """Parse a non-empty trimmed string value."""
    value = (raw or "").strip()
    if not value:
        raise ValueError(f"{field_name}: must not be blank")
    return value


def _parse_bool(raw: str | None, field_name: str) -> bool:
    """Parse strict 'true' or 'false' text per docs/DATA_DICTIONARY.md."""
    cleaned = (raw or "").strip().lower()
    if cleaned == "true":
        return True
    if cleaned == "false":
        return False
    raise ValueError(f"{field_name}: expected 'true' or 'false', got {raw!r}")


def _parse_float(raw: str | None, field_name: str) -> float:
    """Parse a finite floating-point value from CSV text."""
    cleaned = _parse_text(raw, field_name)
    try:
        value = float(cleaned)
    except ValueError as exc:
        raise ValueError(f"{field_name}: invalid number {raw!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"{field_name}: must be finite, got {raw!r}")
    return value


def _format_validation_error(exc: ValidationError) -> str:
    """Flatten Pydantic validation errors into a concise single-line summary."""
    parts = []
    for err in exc.errors():
        loc = ".".join(str(item) for item in err["loc"])
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def _load_csv(
    path: Path,
    required_columns: tuple[str, ...],
    id_field: str,
    row_parser: Callable[[dict[str, str]], T],
) -> CsvLoadResult[T]:
    """Load and validate CSV rows, skipping malformed or duplicate records."""
    if not path.is_file():
        raise CsvSchemaError(f"CSV file not found: {path}")

    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise CsvSchemaError(f"CSV file {path.name} is empty or missing a header row")

        reader.fieldnames = [name.strip() if name is not None else "" for name in reader.fieldnames]
        missing_columns = [col for col in required_columns if col not in reader.fieldnames]
        if missing_columns:
            raise CsvSchemaError(
                f"CSV file {path.name} is missing required columns: {', '.join(missing_columns)}"
            )

        items: list[T] = []
        issues: list[CsvIssue] = []
        seen_ids: set[str] = set()

        for row_number, raw_row in enumerate(reader, start=2):
            raw_id = (raw_row.get(id_field) or "").strip() or None

            if None in raw_row:
                issue = CsvIssue(
                    file_name=path.name,
                    row_number=row_number,
                    record_id=raw_id,
                    reason="Row contains unexpected extra columns",
                )
                issues.append(issue)
                logger.warning("Skipped %s row %d (%s): %s", path.name, row_number, raw_id, issue.reason)
                continue

            if any(raw_row.get(col) is None for col in required_columns):
                issue = CsvIssue(
                    file_name=path.name,
                    row_number=row_number,
                    record_id=raw_id,
                    reason="Row is missing one or more column values",
                )
                issues.append(issue)
                logger.warning("Skipped %s row %d (%s): %s", path.name, row_number, raw_id, issue.reason)
                continue

            try:
                parsed = row_parser(raw_row)
            except ValidationError as exc:
                reason = _format_validation_error(exc)
                issue = CsvIssue(path.name, row_number, raw_id, reason)
                issues.append(issue)
                logger.warning("Skipped %s row %d (%s): %s", path.name, row_number, raw_id, reason)
                continue
            except ValueError as exc:
                reason = str(exc)
                issue = CsvIssue(path.name, row_number, raw_id, reason)
                issues.append(issue)
                logger.warning("Skipped %s row %d (%s): %s", path.name, row_number, raw_id, reason)
                continue

            record_id = getattr(parsed, id_field)
            if record_id in seen_ids:
                reason = f"Duplicate {id_field} {record_id!r}; keeping first occurrence"
                issue = CsvIssue(path.name, row_number, record_id, reason)
                issues.append(issue)
                logger.warning("Skipped %s row %d (%s): %s", path.name, row_number, record_id, reason)
                continue

            seen_ids.add(record_id)
            items.append(parsed)

    return CsvLoadResult(items=items, issues=issues)


def _parse_driver_row(row: dict[str, str]) -> Driver:
    """Convert one CSV dictionary row into a validated Driver model."""
    return Driver(
        driver_id=_parse_text(row["driver_id"], "driver_id"),
        name=_parse_text(row["name"], "name"),
        licence_class=_parse_text(row["licence_class"], "licence_class"),  # type: ignore[arg-type]
        hazmat_certified=_parse_bool(row["hazmat_certified"], "hazmat_certified"),
        depot=_parse_text(row["depot"], "depot"),  # type: ignore[arg-type]
        hours_driven_today=_parse_float(row["hours_driven_today"], "hours_driven_today"),
        on_duty=_parse_bool(row["on_duty"], "on_duty"),
        rating=_parse_float(row["rating"], "rating"),
    )


def _parse_truck_row(row: dict[str, str]) -> Truck:
    """Convert one CSV dictionary row into a validated Truck model."""
    return Truck(
        truck_id=_parse_text(row["truck_id"], "truck_id"),
        type=_parse_text(row["type"], "type"),  # type: ignore[arg-type]
        capacity_kg=_parse_float(row["capacity_kg"], "capacity_kg"),
        capacity_m3=_parse_float(row["capacity_m3"], "capacity_m3"),
        gvw_kg=_parse_float(row["gvw_kg"], "gvw_kg"),
        refrigerated=_parse_bool(row["refrigerated"], "refrigerated"),
        hazmat_approved=_parse_bool(row["hazmat_approved"], "hazmat_approved"),
        depot=_parse_text(row["depot"], "depot"),  # type: ignore[arg-type]
        status=_parse_text(row["status"], "status"),  # type: ignore[arg-type]
    )


def _parse_order_row(row: dict[str, str]) -> OrderRequest:
    """Convert one CSV dictionary row into a validated OrderRequest model."""
    return OrderRequest(
        order_id=_parse_text(row["order_id"], "order_id"),
        customer=_parse_text(row["customer"], "customer"),
        pickup_lat=_parse_float(row["pickup_lat"], "pickup_lat"),
        pickup_lon=_parse_float(row["pickup_lon"], "pickup_lon"),
        drop_lat=_parse_float(row["drop_lat"], "drop_lat"),
        drop_lon=_parse_float(row["drop_lon"], "drop_lon"),
        weight_kg=_parse_float(row["weight_kg"], "weight_kg"),
        volume_m3=_parse_float(row["volume_m3"], "volume_m3"),
        temp_controlled=_parse_bool(row["temp_controlled"], "temp_controlled"),
        hazmat=_parse_bool(row["hazmat"], "hazmat"),
        priority=_parse_text(row["priority"], "priority"),  # type: ignore[arg-type]
    )


def load_drivers_csv(path: Path) -> CsvLoadResult[Driver]:
    """Load and validate drivers from CSV."""
    return _load_csv(path, DRIVER_COLUMNS, "driver_id", _parse_driver_row)


def load_trucks_csv(path: Path) -> CsvLoadResult[Truck]:
    """Load and validate trucks from CSV."""
    return _load_csv(path, TRUCK_COLUMNS, "truck_id", _parse_truck_row)


def load_orders_csv(path: Path) -> CsvLoadResult[OrderRequest]:
    """Load and validate orders from CSV."""
    return _load_csv(path, ORDER_COLUMNS, "order_id", _parse_order_row)
