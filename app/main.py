"""FastAPI application entry point and HTTP endpoints for the Order Routing API."""

from contextlib import asynccontextmanager
import threading
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.config import Settings
from app.models import AssignmentStatus, OrderRequest
from app.routing import RoutingBlocked
from app.schemas import (
    AssignmentRecord,
    BatchRouteRequest,
    BatchRouteResponse,
    DriverResponse,
    RouteOrderResponse,
    TruckResponse,
    UnroutableOrderResponse,
)
from app.store import (
    AssignmentNotFoundError,
    AssignmentStateError,
    FleetStore,
    OrderConflictError,
)


class HealthResponse(BaseModel):
    """Health check response payload."""

    status: str
    service: str
    version: str


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or Settings.from_env()
    init_lock = threading.Lock()

    def get_store() -> FleetStore:
        """Lazily initialize or return the application's FleetStore."""
        if application.state.store is None:
            with init_lock:
                if application.state.store is None:
                    application.state.store = FleetStore(resolved_settings)
        return application.state.store

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        get_store()
        try:
            yield
        finally:
            if application.state.store is not None:
                application.state.store.close()
                application.state.store = None

    application = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.app_version,
        description="Routes delivery orders to valid driver and truck pairs across depots.",
        lifespan=lifespan,
    )
    application.state.store = None
    application.state.settings = resolved_settings

    @application.get("/health", response_model=HealthResponse, tags=["health"])
    def health_check() -> HealthResponse:
        """Report whether the service is up."""
        return HealthResponse(
            status="ok",
            service=resolved_settings.app_name,
            version=resolved_settings.app_version,
        )

    @application.get("/drivers", response_model=list[DriverResponse], tags=["fleet"])
    def list_drivers(
        available_only: bool = Query(
            default=False,
            description="When true, return only on-duty drivers not assigned to an open order.",
        ),
    ) -> list[DriverResponse]:
        """List current driver state with optional availability filter."""
        return get_store().list_drivers(available_only=available_only)

    @application.get("/trucks", response_model=list[TruckResponse], tags=["fleet"])
    def list_trucks(
        available_only: bool = Query(
            default=False,
            description="When true, return only available trucks not assigned to an open order.",
        ),
    ) -> list[TruckResponse]:
        """List current truck state with optional availability filter."""
        return get_store().list_trucks(available_only=available_only)

    @application.post(
        "/orders/route",
        response_model=RouteOrderResponse,
        responses={
            409: {"description": "Order ID already exists with conflicting attributes"},
            422: {
                "model": UnroutableOrderResponse,
                "description": "Invalid input or no valid driver and truck pair found",
            },
        },
        tags=["routing"],
    )
    def route_order(order: OrderRequest) -> RouteOrderResponse | JSONResponse:
        """Route a single order to the best valid driver and truck pair."""
        try:
            result = get_store().route_order(order)
        except OrderConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

        if isinstance(result, RoutingBlocked):
            payload = UnroutableOrderResponse(
                order_id=result.order_id,
                message=result.message,
                blocking_reasons=result.blocking_reasons,
            )
            return JSONResponse(
                status_code=422,
                content=payload.model_dump(mode="json"),
            )
        return result

    @application.post(
        "/orders/route-batch",
        response_model=BatchRouteResponse,
        tags=["routing"],
    )
    def route_batch(
        payload: BatchRouteRequest | Annotated[list[OrderRequest], Field(min_length=1)],
    ) -> BatchRouteResponse:
        """Route a batch of orders in priority and constraint order."""
        orders = payload.orders if isinstance(payload, BatchRouteRequest) else payload
        return get_store().route_batch(orders)

    @application.get("/assignments", response_model=list[AssignmentRecord], tags=["assignments"])
    def list_assignments(
        assignment_status: AssignmentStatus | None = Query(
            default=None,
            alias="status",
            description="Optional filter by assignment status (assigned, completed, cancelled).",
        ),
    ) -> list[AssignmentRecord]:
        """List all recorded assignments."""
        return get_store().list_assignments(status=assignment_status)

    @application.get(
        "/assignments/{order_id}",
        response_model=AssignmentRecord,
        responses={404: {"description": "Assignment not found"}},
        tags=["assignments"],
    )
    def get_assignment(order_id: str) -> AssignmentRecord:
        """Fetch the assignment record for a specific order ID."""
        record = get_store().get_assignment(order_id)
        if record is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Assignment for order {order_id!r} not found.",
            )
        return record

    @application.delete(
        "/assignments/{order_id}",
        response_model=AssignmentRecord,
        responses={
            404: {"description": "Assignment not found"},
            409: {"description": "Assignment cannot be cancelled in its current state"},
        },
        tags=["assignments"],
    )
    def cancel_assignment(order_id: str) -> AssignmentRecord:
        """Cancel an open assignment and free its driver and truck."""
        try:
            return get_store().cancel_assignment(order_id)
        except AssignmentNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc
        except AssignmentStateError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

    @application.post(
        "/assignments/{order_id}/complete",
        response_model=AssignmentRecord,
        responses={
            404: {"description": "Assignment not found"},
            409: {"description": "Assignment cannot be completed in its current state"},
        },
        tags=["assignments"],
    )
    def complete_assignment(order_id: str) -> AssignmentRecord:
        """Mark an open assignment delivered, free resources, and add trip hours to driver."""
        try:
            return get_store().complete_assignment(order_id)
        except AssignmentNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc
        except AssignmentStateError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

    return application


app = create_app()
