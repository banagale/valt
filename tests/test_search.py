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


def _build_recording_search_app(calls: list[tuple[str, dict]]) -> FastAPI:
    """Return a test app whose mock DB records each statement and its parameters and finds nothing."""
    from unittest.mock import AsyncMock, MagicMock

    from tests.conftest import create_test_app
    from valt.server.database import get_db
    from valt.server.middleware.auth import get_api_key_auth

    async def mock_execute(query, params=None, *args, **kwargs):
        calls.append((str(query), dict(params or {})))
        result = MagicMock()
        result.scalar_one_or_none.return_value = "tenant_test"
        result.scalar.return_value = 0
        result.mappings.return_value.all.return_value = []
        return result

    session = AsyncMock()
    session.execute = mock_execute

    async def mock_auth() -> AuthContext:
        return AuthContext(tenant_id="tenant-test-123", key_id="testkey123")

    async def mock_get_db():
        yield session

    app = create_test_app()
    app.dependency_overrides[get_api_key_auth] = mock_auth
    app.dependency_overrides[get_db] = mock_get_db
    return app


async def _search_with_recording(query: str) -> tuple[int, dict, dict]:
    """Search through the recording app; return status, body and the result query parameters."""
    calls: list[tuple[str, dict]] = []
    app = _build_recording_search_app(calls)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        response = await ac.get(f"/api/v1/search{query}")
    result_params = [params for sql, params in calls if "ts_headline" in sql]
    return response.status_code, response.json(), result_params[0] if result_params else {}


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
async def test_search_accepts_valid_query() -> None:
    """GET /api/v1/search with a non-empty query runs the search with that query."""
    status_code, body, params = await _search_with_recording("?q=hello")
    assert status_code == 200
    assert body == {"results": [], "total": 0}
    assert params["q"] == "hello"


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
async def test_search_accepts_limit_at_max() -> None:
    """GET /api/v1/search with limit=200 queries for up to 200 results."""
    status_code, body, params = await _search_with_recording("?q=hello&limit=200")
    assert status_code == 200
    assert body == {"results": [], "total": 0}
    assert params == {"q": "hello", "limit": 200}


@pytest.mark.asyncio
async def test_search_default_limit_is_valid() -> None:
    """GET /api/v1/search without limit uses the default of 50."""
    status_code, body, params = await _search_with_recording("?q=hello")
    assert status_code == 200
    assert body == {"results": [], "total": 0}
    assert params == {"q": "hello", "limit": 50}


@pytest.mark.asyncio
async def test_search_rejects_limit_below_minimum(search_client: AsyncClient) -> None:
    """GET /api/v1/search with limit=-1 returns 422."""
    response = await search_client.get("/api/v1/search?q=hello&limit=-1")
    assert response.status_code == 422
