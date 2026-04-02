from __future__ import annotations

from fastapi import APIRouter

from valt.server.schemas import HealthResponse

router = APIRouter(prefix="/api/v1", tags=["health"])


@router.get("/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    """Return server health status."""
    return HealthResponse(status="ok", version="0.1.0")
