"""FastAPI application entry point for the Order Routing API."""

from fastapi import FastAPI
from pydantic import BaseModel

from app.config import DEFAULT_SETTINGS, Settings


class HealthResponse(BaseModel):
    """Health check response payload."""

    status: str
    service: str
    version: str


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or DEFAULT_SETTINGS
    application = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.app_version,
        description="Routes delivery orders to valid driver and truck pairs across depots.",
    )

    @application.get("/health", response_model=HealthResponse, tags=["health"])
    def health_check() -> HealthResponse:
        """Report whether the service is up."""
        return HealthResponse(
            status="ok",
            service=resolved_settings.app_name,
            version=resolved_settings.app_version,
        )

    return application


app = create_app()
