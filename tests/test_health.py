"""Tests for the health check endpoint."""

from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_health_returns_200(client: AsyncClient) -> None:
    """GET /api/v1/health returns HTTP 200."""
    response = await client.get("/api/v1/health")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_health_returns_status_ok(client: AsyncClient) -> None:
    """GET /api/v1/health returns status 'ok'."""
    response = await client.get("/api/v1/health")
    data = response.json()
    assert data["status"] == "ok"


@pytest.mark.asyncio
async def test_health_returns_version(client: AsyncClient) -> None:
    """GET /api/v1/health returns a non-empty version string."""
    response = await client.get("/api/v1/health")
    data = response.json()
    assert "version" in data
    assert isinstance(data["version"], str)
    assert len(data["version"]) > 0


@pytest.mark.asyncio
async def test_health_response_schema(client: AsyncClient) -> None:
    """GET /api/v1/health response contains exactly the expected fields."""
    response = await client.get("/api/v1/health")
    data = response.json()
    assert set(data.keys()) == {"status", "version"}


@pytest.mark.asyncio
async def test_health_reports_package_version(client: AsyncClient) -> None:
    """The health version comes from the package, not a hardcoded string."""
    import valt

    response = await client.get("/api/v1/health")
    assert response.json()["version"] == valt.__version__
