"""Tests for search endpoint request validation."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from valt.server.middleware.auth import AuthContext


def _make_mock_db_session():
    """Return an AsyncMock db session with enough structure to pass search queries."""
    from unittest.mock import AsyncMock, MagicMock

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = "tenant_test"
    mock_result.scalar.return_value = 0
    mock_result.mappings.return_value.all.return_value = []

    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_result
    return mock_session


def _build_search_app() -> FastAPI:
    """Return a test app where API key auth is bypassed for search tests."""
    from tests.conftest import create_test_app
    from valt.server.database import get_db
    from valt.server.middleware.auth import get_api_key_auth

    test_app = create_test_app()

    async def mock_auth() -> AuthContext:
        return AuthContext(tenant_id="tenant-test-123", key_id="testkey123")

    mock_session = _make_mock_db_session()

    async def mock_get_db():
        yield mock_session

    test_app.dependency_overrides[get_api_key_auth] = mock_auth
    test_app.dependency_overrides[get_db] = mock_get_db

    return test_app


@pytest.fixture
def search_app() -> FastAPI:
    return _build_search_app()


@pytest.fixture
async def search_client(search_app: FastAPI) -> AsyncClient:
    async with AsyncClient(
        transport=ASGITransport(app=search_app),
        base_url="http://testserver",
    ) as ac:
        yield ac


# ---------------------------------------------------------------------------
# Authentication required
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_requires_auth(client: AsyncClient) -> None:
    """GET /api/v1/search returns 401 when no API key is provided."""
    response = await client.get("/api/v1/search?q=hello")
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Query parameter validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_requires_q_parameter(search_client: AsyncClient) -> None:
    """GET /api/v1/search without 'q' parameter returns 422."""
    response = await search_client.get("/api/v1/search")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_search_rejects_empty_query(search_client: AsyncClient) -> None:
    """GET /api/v1/search with q='' returns 422 (min_length=1)."""
    response = await search_client.get("/api/v1/search?q=")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_search_accepts_valid_query(search_client: AsyncClient) -> None:
    """GET /api/v1/search with a non-empty query passes parameter validation."""
    # May fail at DB level but should not be a 422.
    response = await search_client.get("/api/v1/search?q=hello")
    assert response.status_code != 422


@pytest.mark.asyncio
async def test_search_rejects_limit_above_200(search_client: AsyncClient) -> None:
    """GET /api/v1/search returns 422 when limit exceeds 200."""
    response = await search_client.get("/api/v1/search?q=hello&limit=201")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_search_rejects_limit_zero(search_client: AsyncClient) -> None:
    """GET /api/v1/search returns 422 when limit=0 (minimum is 1)."""
    response = await search_client.get("/api/v1/search?q=hello&limit=0")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_search_accepts_limit_at_max(search_client: AsyncClient) -> None:
    """GET /api/v1/search with limit=200 passes validation."""
    response = await search_client.get("/api/v1/search?q=hello&limit=200")
    assert response.status_code != 422


@pytest.mark.asyncio
async def test_search_default_limit_is_valid(search_client: AsyncClient) -> None:
    """GET /api/v1/search without limit uses the default (50) which is valid."""
    response = await search_client.get("/api/v1/search?q=hello")
    assert response.status_code != 422


@pytest.mark.asyncio
async def test_search_rejects_limit_below_minimum(search_client: AsyncClient) -> None:
    """GET /api/v1/search with limit=-1 returns 422."""
    response = await search_client.get("/api/v1/search?q=hello&limit=-1")
    assert response.status_code == 422
