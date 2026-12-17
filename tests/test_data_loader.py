"""Unit tests for defensive CSV loading of drivers, trucks, and sample orders."""

from pathlib import Path

import pytest

from app.config import DATA_DIR
from app.data_loader import (
    CsvSchemaError,
    load_drivers_csv,
    load_orders_csv,
    load_trucks_csv,
)
from app.models import TruckStatus


def test_load_sample_drivers_csv() -> None:
    """All 30 sample drivers load cleanly with expected off-duty and hour values."""
    result = load_drivers_csv(DATA_DIR / "drivers.csv")

    assert len(result.items) == 30
    assert result.issues == []

    by_id = {d.driver_id: d for d in result.items}
    assert by_id["D001"].on_duty is False
    assert by_id["D002"].on_duty is False
    assert by_id["D007"].hours_driven_today == 8.5


def test_load_sample_trucks_csv() -> None:
    """All 32 sample trucks load cleanly with maintenance trucks preserved."""
    result = load_trucks_csv(DATA_DIR / "trucks.csv")

    assert len(result.items) == 32
    assert result.issues == []

    by_id = {t.truck_id: t for t in result.items}
    assert by_id["T004"].status is TruckStatus.MAINTENANCE
    assert by_id["T011"].status is TruckStatus.MAINTENANCE


def test_load_sample_orders_csv_flags_invalid_and_duplicate_rows() -> None:
    """Sample orders.csv surfaces O0028 (zero weight) and duplicate O0001 cleanly."""
    result = load_orders_csv(DATA_DIR / "orders.csv")

    assert len(result.items) == 28
    assert len(result.issues) == 2

    issue_ids = {issue.record_id for issue in result.issues}
    assert issue_ids == {"O0028", "O0001"}

    by_id = {o.order_id: o for o in result.items}
    # First O0001 (Customer 13, temp_controlled=True) is preserved over row 31 duplicate.
    assert by_id["O0001"].customer == "Customer 13"
    assert by_id["O0001"].temp_controlled is True
    assert "O0028" not in by_id


def test_load_drivers_csv_skips_corrupt_and_duplicate_rows(tmp_path: Path) -> None:
    """Untrusted CSV rows (bad bool, NaN, out-of-range rating, duplicate ID, extra cols) are skipped."""
    csv_path = tmp_path / "drivers.csv"
    csv_path.write_text(
        "\n".join(
            [
                "driver_id,name,licence_class,hazmat_certified,depot,hours_driven_today,on_duty,rating",
                "D001,Good Driver,HMV,true,DEL,1.5,true,4.5",
                "D001,Duplicate Driver,LMV,false,DEL,0,true,4.0",
                "D002,Bad Bool,LMV,yes,BOM,1.0,true,4.0",
                "D003,NaN Hours,LMV,false,BLR,nan,true,4.0",
                "D004,Bad Rating,LMV,false,HYD,1.0,true,5.5",
                "D005,Bad Depot,LMV,false,CCU,1.0,true,4.0",
                "D006,Extra Col,LMV,false,DEL,1.0,true,4.0,unexpected",
                "D007,Short Row,LMV,false,DEL",
                "D008,Second Good,LMV,false,BOM,2.0,false,3.8",
            ]
        ),
        encoding="utf-8",
    )

    result = load_drivers_csv(csv_path)
    assert [d.driver_id for d in result.items] == ["D001", "D008"]
    assert result.items[0].name == "Good Driver"
    assert len(result.issues) == 7
    assert any("Duplicate" in issue.reason for issue in result.issues)


def test_load_trucks_csv_skips_invalid_rows(tmp_path: Path) -> None:
    """Malformed truck rows (zero capacity, unknown type, bad status) are skipped."""
    csv_path = tmp_path / "trucks.csv"
    csv_path.write_text(
        "\n".join(
            [
                "truck_id,type,capacity_kg,capacity_m3,gvw_kg,refrigerated,hazmat_approved,depot,status",
                "T001,mini,750,4.0,1800,false,false,DEL,available",
                "T002,mini,0,4.0,1800,false,false,DEL,available",
                "T003,unknown_van,750,4.0,1800,false,false,DEL,available",
                "T004,lcv,2000,12.0,4500,false,false,DEL,retired",
                "T001,lcv,2000,12.0,4500,false,false,DEL,available",
            ]
        ),
        encoding="utf-8",
    )

    result = load_trucks_csv(csv_path)
    assert [t.truck_id for t in result.items] == ["T001"]
    assert len(result.issues) == 4


def test_load_csv_raises_on_missing_file_or_columns(tmp_path: Path) -> None:
    """Missing files or missing required columns raise CsvSchemaError."""
    with pytest.raises(CsvSchemaError, match="not found"):
        load_drivers_csv(tmp_path / "missing.csv")

    bad_header = tmp_path / "bad_trucks.csv"
    bad_header.write_text("truck_id,type,depot\nT001,mini,DEL\n", encoding="utf-8")
    with pytest.raises(CsvSchemaError, match="missing required columns"):
        load_trucks_csv(bad_header)
