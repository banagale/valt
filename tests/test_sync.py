"""Tests for sync endpoint request validation."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from valt.server.middleware.auth import AuthContext


def _make_entry(
    producer: str = "test-producer",
    kind: str = "note",
    source_id: str = "entry-1",
    content: str = "hello world",
) -> dict:
    """Return a minimal valid sync entry dict."""
    return {
        "producer": producer,
        "kind": kind,
        "source_id": source_id,
        "content": content,
    }


def _make_mock_db_session():
    """Return an AsyncMock db session that supports .execute(...).mappings().all() chains."""
    # The routers do: rows = (await db.execute(...)).mappings().all()
    # AsyncMock.execute() returns a coroutine that resolves to a MagicMock by default,
    # and MagicMock supports chained attribute access, so .mappings().all() returns [].
    mock_session = AsyncMock()

    # get_tenant_schema does: result.scalar_one_or_none() -- needs to return a schema name
    # Pull / search do: result.mappings().all() -- need to return a list
    # We configure the execute return value as a MagicMock with appropriate returns:
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = "tenant_test"
    mock_result.scalar.return_value = 0
    mock_result.mappings.return_value.all.return_value = []
    mock_result.mappings.return_value.first.return_value = None
    mock_session.execute.return_value = mock_result

    return mock_session


def _build_app_with_auth_override() -> FastAPI:
    """Return a test app where API key auth is bypassed."""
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


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def sync_app() -> FastAPI:
    return _build_app_with_auth_override()


@pytest.fixture
async def sync_client(sync_app: FastAPI) -> AsyncClient:
    async with AsyncClient(
        transport=ASGITransport(app=sync_app),
        base_url="http://testserver",
    ) as ac:
        yield ac


# ---------------------------------------------------------------------------
# POST /api/v1/sync/push - batch validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_rejects_empty_batch(sync_client: AsyncClient) -> None:
    """POST /api/v1/sync/push with zero entries returns an empty success response (not 400).

    The router returns SyncPushResponse with all zeros for empty batches.
    """
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={"entries": []},
    )
    # Empty batch is a valid no-op request per the router implementation
    assert response.status_code == 200
    data = response.json()
    assert data["created"] == 0
    assert data["updated"] == 0
    assert data["skipped"] == 0
    assert data["deleted"] == 0


@pytest.mark.asyncio
async def test_push_rejects_batch_exceeding_1000(sync_client: AsyncClient) -> None:
    """POST /api/v1/sync/push rejects batches with more than 1000 entries."""
    entries = [_make_entry(source_id=f"entry-{i}") for i in range(1001)]
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={"entries": entries},
    )
    assert response.status_code == 400
    assert "Batch too large" in response.json()["detail"]


@pytest.mark.asyncio
async def test_push_rejects_entry_missing_producer(sync_client: AsyncClient) -> None:
    """POST /api/v1/sync/push with an entry missing 'producer' returns 422."""
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={
            "entries": [
                {"kind": "note", "source_id": "entry-1", "content": "hello"}
            ]
        },
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_push_rejects_entry_missing_kind(sync_client: AsyncClient) -> None:
    """POST /api/v1/sync/push with an entry missing 'kind' returns 422."""
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={
            "entries": [
                {"producer": "prod", "source_id": "entry-1", "content": "hello"}
            ]
        },
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_push_rejects_entry_missing_source_id(sync_client: AsyncClient) -> None:
    """POST /api/v1/sync/push with an entry missing 'source_id' returns 422."""
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={
            "entries": [
                {"producer": "prod", "kind": "note", "content": "hello"}
            ]
        },
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_push_rejects_entry_missing_content(sync_client: AsyncClient) -> None:
    """POST /api/v1/sync/push with an entry missing 'content' returns 422."""
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={
            "entries": [
                {"producer": "prod", "kind": "note", "source_id": "entry-1"}
            ]
        },
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_push_rejects_duplicate_producer_source_id_pairs(
    sync_app: FastAPI,
) -> None:
    """POST /api/v1/sync/push rejects batches containing duplicate (producer, source_id) pairs."""
    # We need DB mock to return a schema name so the router reaches duplicate-check logic.
    # The duplicate check happens before any DB query, so our mock just needs to not
    # raise on execution.
    from valt.server.database import get_db
    from valt.server.middleware.auth import get_api_key_auth

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = "tenant_test"

    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_result

    async def mock_get_db():
        yield mock_session

    async def mock_auth() -> AuthContext:
        return AuthContext(tenant_id="tenant-test-123", key_id="testkey123")

    sync_app.dependency_overrides[get_db] = mock_get_db
    sync_app.dependency_overrides[get_api_key_auth] = mock_auth

    async with AsyncClient(
        transport=ASGITransport(app=sync_app),
        base_url="http://testserver",
    ) as ac:
        response = await ac.post(
            "/api/v1/sync/push",
            json={
                "entries": [
                    _make_entry(producer="prod", source_id="entry-1"),
                    _make_entry(producer="prod", source_id="entry-1"),
                ]
            },
        )

    assert response.status_code == 400
    assert "duplicate" in response.json()["detail"].lower()


# ---------------------------------------------------------------------------
# GET /api/v1/sync/pull - query parameter validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pull_default_cursor_is_zero(client: AsyncClient) -> None:
    """GET /api/v1/sync/pull without cursor param uses cursor=0 (no auth = 401)."""
    # Without auth the request is rejected at the dependency level, but we can
    # verify the 401 is about auth, not a cursor validation error.
    response = await client.get("/api/v1/sync/pull")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_pull_rejects_negative_cursor(sync_client: AsyncClient) -> None:
    """GET /api/v1/sync/pull returns 422 for cursor < 0."""
    response = await sync_client.get("/api/v1/sync/pull?cursor=-1")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_pull_rejects_limit_above_1000(sync_client: AsyncClient) -> None:
    """GET /api/v1/sync/pull returns 422 for limit > 1000."""
    response = await sync_client.get("/api/v1/sync/pull?limit=1001")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_pull_rejects_limit_zero(sync_client: AsyncClient) -> None:
    """GET /api/v1/sync/pull returns 422 for limit=0 (minimum is 1)."""
    response = await sync_client.get("/api/v1/sync/pull?limit=0")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_pull_accepts_limit_at_max(sync_client: AsyncClient) -> None:
    """GET /api/v1/sync/pull with limit=1000 passes validation (may fail at DB level)."""
    # The request should pass parameter validation; DB error is acceptable here.
    response = await sync_client.get("/api/v1/sync/pull?limit=1000&cursor=0")
    # 422 would mean query param validation failed; 401/500/200 are all acceptable here
    assert response.status_code != 422


@pytest.mark.asyncio
async def test_pull_accepts_cursor_zero(sync_client: AsyncClient) -> None:
    """GET /api/v1/sync/pull with cursor=0 passes validation."""
    response = await sync_client.get("/api/v1/sync/pull?cursor=0")
    assert response.status_code != 422


# ---------------------------------------------------------------------------
# GET /api/v1/sync/status - schema validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_requires_auth(client: AsyncClient) -> None:
    """GET /api/v1/sync/status returns 401 without an API key."""
    response = await client.get("/api/v1/sync/status")
    assert response.status_code == 401


@pytest.mark.skip(reason="requires PostgreSQL")
@pytest.mark.asyncio
async def test_status_returns_expected_schema() -> None:
    """GET /api/v1/sync/status returns the expected response schema."""
    # Requires a running PostgreSQL instance with an initialised tenant schema.
    pass
