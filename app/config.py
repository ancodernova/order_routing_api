"""Configuration and domain constants derived from ASSIGNMENT.md and DATA_DICTIONARY.md."""

from dataclasses import dataclass
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DEFAULT_DB_PATH = BASE_DIR / "routing_state.db"

# Routing rule constants (ASSIGNMENT.md Part A & docs/DATA_DICTIONARY.md)
EARTH_RADIUS_KM: float = 6371.0
MAX_DAILY_DRIVING_HOURS: float = 9.0
MAX_PICKUP_DISTANCE_KM: float = 100.0
AVERAGE_SPEED_KMH: float = 40.0
HANDLING_HOURS: float = 0.5
HEAVY_GVW_THRESHOLD_KG: int = 7500

# Depot coordinates (docs/DATA_DICTIONARY.md)
DEPOT_COORDINATES: dict[str, tuple[float, float]] = {
    "DEL": (28.6139, 77.2090),
    "BOM": (19.0760, 72.8777),
    "BLR": (12.9716, 77.5946),
    "HYD": (17.3850, 78.4867),
}


@dataclass(frozen=True)
class Settings:
    """Application settings."""

    app_name: str = "Order Routing API"
    app_version: str = "0.1.0"
    drivers_csv_path: Path = DATA_DIR / "drivers.csv"
    trucks_csv_path: Path = DATA_DIR / "trucks.csv"
    db_path: Path | str = DEFAULT_DB_PATH

    @classmethod
    def from_env(cls) -> "Settings":
        """Build settings dynamically, honoring environment overrides."""
        env_db = os.environ.get("ORDER_ROUTING_DB_PATH")
        return cls(db_path=Path(env_db) if env_db else DEFAULT_DB_PATH)


DEFAULT_SETTINGS = Settings()
