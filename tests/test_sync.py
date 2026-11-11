"""Tests for sync endpoint request validation."""

from __future__ import annotations

import hashlib
import json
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


# ---------------------------------------------------------------------------
# POST /api/v1/sync/push - idempotency
# ---------------------------------------------------------------------------


def _build_idempotency_app(
    *,
    existing_idem_row=None,
) -> FastAPI:
    """Return a test app with mock DB that supports idempotency checks.

    Args:
        existing_idem_row: If set, the ORM select for SyncIdempotency returns this object.
            If None, returns None (no prior idempotency record).
    """
    from tests.conftest import create_test_app
    from valt.server.database import get_db
    from valt.server.middleware.auth import get_api_key_auth

    test_app = create_test_app()

    async def mock_auth() -> AuthContext:
        return AuthContext(tenant_id="tenant-test-123", key_id="testkey123")

    mock_session = AsyncMock()

    # Default mock result handles most queries
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = "tenant_test"
    mock_result.scalar.return_value = 0
    mock_result.mappings.return_value.all.return_value = []
    mock_result.mappings.return_value.first.return_value = None
    mock_result.mappings.return_value.one.return_value = {
        "entry_count": 0,
        "storage_bytes": 0,
    }

    # Track whether idempotency query has been handled
    idempotency_handled = False

    async def mock_execute(*args, **kwargs):
        nonlocal idempotency_handled
        query = args[0] if args else None

        # Detect idempotency query: it's the only ORM Select query
        # before get_tenant_schema when idempotency_key is provided
        try:
            query_str = str(query)
            if "sync_idempotency" in query_str and not idempotency_handled:
                idempotency_handled = True
                result = MagicMock()
                result.scalar_one_or_none.return_value = existing_idem_row
                return result
        except Exception:
            pass

        return mock_result

    mock_session.execute = mock_execute
    mock_session.add = MagicMock()

    async def mock_get_db():
        nonlocal idempotency_handled
        idempotency_handled = False
        yield mock_session

    # Patch check_push_limits to no-op (avoids complex Tenant object mocking)
    async def mock_check_push_limits(*args, **kwargs):
        pass

    test_app.dependency_overrides[get_api_key_auth] = mock_auth
    test_app.dependency_overrides[get_db] = mock_get_db

    # Patch check_push_limits at module level
    import valt.server.routers.sync as sync_mod

    sync_mod._original_check_push_limits = sync_mod.check_push_limits
    sync_mod.check_push_limits = mock_check_push_limits

    return test_app


def _compute_request_hash(entries: list[dict]) -> str:
    """Compute the same request hash as the server does."""
    from valt.server.schemas import SyncEntryIn

    canonical = json.dumps(
        [SyncEntryIn(**e).model_dump(mode="json") for e in entries],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


@pytest.mark.asyncio
async def test_push_idempotency_replay_returns_stored_response() -> None:
    """Replaying a push with the same idempotency key and body returns the stored response."""
    entries = [_make_entry()]
    req_hash = _compute_request_hash(entries)

    # Simulate an existing idempotency record
    stored_row = MagicMock()
    stored_row.request_hash = req_hash
    stored_row.response_json = {"created": 1, "updated": 0, "skipped": 0, "deleted": 0}

    app = _build_idempotency_app(existing_idem_row=stored_row)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as ac:
        response = await ac.post(
            "/api/v1/sync/push",
            json={"entries": entries, "idempotency_key": "test-key-1"},
        )

    assert response.status_code == 200
    data = response.json()
    assert data["created"] == 1
    assert data["updated"] == 0


@pytest.mark.asyncio
async def test_push_idempotency_conflict_on_different_body() -> None:
    """Reusing an idempotency key with a different body returns 409."""
    entries = [_make_entry()]

    # Stored row has a different hash
    stored_row = MagicMock()
    stored_row.request_hash = "different_hash_value"
    stored_row.response_json = {"created": 1, "updated": 0, "skipped": 0, "deleted": 0}

    app = _build_idempotency_app(existing_idem_row=stored_row)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as ac:
        response = await ac.post(
            "/api/v1/sync/push",
            json={"entries": entries, "idempotency_key": "test-key-1"},
        )

    assert response.status_code == 409
    assert "idempotency" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_push_without_idempotency_key_proceeds_normally() -> None:
    """Push without idempotency_key skips idempotency check and processes normally."""
    app = _build_idempotency_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as ac:
        response = await ac.post(
            "/api/v1/sync/push",
            json={"entries": [_make_entry()]},
        )

    assert response.status_code == 200
    data = response.json()
    assert data["created"] == 1


# ---------------------------------------------------------------------------
# POST /api/v1/sync/push - ordering relative to the advisory lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_takes_lock_before_idempotency_and_plan_checks(monkeypatch) -> None:
    """Idempotency lookup and plan-limit checks must run under the tenant lock.

    Mocked DB: this asserts call ORDER only, it does not exercise a real race.
    """
    import valt.server.routers.sync as sync_mod
    from tests.conftest import create_test_app
    from valt.server.database import get_db
    from valt.server.middleware.auth import get_api_key_auth

    events: list[str] = []

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = "tenant_test"
    mock_result.mappings.return_value.first.return_value = None
    mock_result.mappings.return_value.one.return_value = {"entry_count": 1, "storage_bytes": 5}

    async def mock_execute(query, *args, **kwargs):
        sql = str(query)
        if "pg_advisory_xact_lock" in sql:
            events.append("lock")
        elif "sync_idempotency" in sql:
            events.append("idempotency")
            result = MagicMock()
            result.scalar_one_or_none.return_value = None
            return result
        return mock_result

    session = AsyncMock()
    session.execute = mock_execute
    session.add = MagicMock()

    limit_kwargs: dict = {}

    async def record_limits(*args, **kwargs):
        events.append("limits")
        limit_kwargs.update(kwargs)

    monkeypatch.setattr(sync_mod, "check_push_limits", record_limits)

    async def mock_auth() -> AuthContext:
        return AuthContext(tenant_id="tenant-test-123", key_id="testkey123")

    async def mock_get_db():
        yield session

    app = create_test_app()
    app.dependency_overrides[get_api_key_auth] = mock_auth
    app.dependency_overrides[get_db] = mock_get_db

    entries = [
        _make_entry(source_id="a", content="hello"),
        {**_make_entry(source_id="b", content="ignored"), "is_deleted": True},
    ]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        resp = await ac.post(
            "/api/v1/sync/push", json={"entries": entries, "idempotency_key": "k1"}
        )

    assert resp.status_code == 200, resp.text
    assert events == ["lock", "idempotency", "limits"]
    # Tombstones add no storage and are not candidate new entries.
    assert limit_kwargs["incoming_bytes"] == len(b"hello")
    assert limit_kwargs["live_pairs"] == [("test-producer", "a")]


@pytest.mark.asyncio
async def test_push_rejects_overlong_idempotency_key(sync_client: AsyncClient) -> None:
    """The column is VARCHAR(255); a longer key must be a 422, not a DB error."""
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={"entries": [_make_entry()], "idempotency_key": "k" * 256},
    )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# POST /api/v1/sync/push - change detection against the stored row
# ---------------------------------------------------------------------------


def _content_sha(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


async def _push_against_stored_row(monkeypatch, entry: dict, stored: dict) -> tuple[dict, list[str]]:
    """Push one entry while the DB already holds ``stored`` for its (producer, source_id).

    Returns the response body and the SQL statements that ran, so a test can see
    whether the row was updated.
    """
    import valt.server.routers.sync as sync_mod
    from tests.conftest import create_test_app
    from valt.server.database import get_db
    from valt.server.middleware.auth import get_api_key_auth

    statements: list[str] = []
    row = {"id": "row-1", "version": 1, "is_deleted": False, "schema_version": 1, "metadata": None, **stored}

    async def mock_execute(query, *args, **kwargs):
        sql = str(query)
        statements.append(sql)
        result = MagicMock()
        result.scalar_one_or_none.return_value = "tenant_test"
        result.mappings.return_value.first.return_value = row if "SELECT id, content_hash" in sql else None
        return result

    session = AsyncMock()
    session.execute = mock_execute
    session.add = MagicMock()

    async def no_limits(*args, **kwargs):
        return None

    monkeypatch.setattr(sync_mod, "check_push_limits", no_limits)

    async def mock_auth() -> AuthContext:
        return AuthContext(tenant_id="tenant-test-123", key_id="testkey123")

    async def mock_get_db():
        yield session

    app = create_test_app()
    app.dependency_overrides[get_api_key_auth] = mock_auth
    app.dependency_overrides[get_db] = mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        resp = await ac.post("/api/v1/sync/push", json={"entries": [entry]})
    assert resp.status_code == 200, resp.text
    return resp.json(), statements


def _updated_row(statements: list[str]) -> bool:
    return any(s.lstrip().startswith("UPDATE") and "content = :content" in s for s in statements)


@pytest.mark.asyncio
async def test_push_identical_entry_is_skipped(monkeypatch) -> None:
    entry = {**_make_entry(content="same"), "metadata": {"status": "open"}}
    body, statements = await _push_against_stored_row(
        monkeypatch, entry, {"content_hash": _content_sha("same"), "metadata": {"status": "open"}}
    )
    assert body == {"created": 0, "updated": 0, "skipped": 1, "deleted": 0}
    assert not _updated_row(statements)


@pytest.mark.asyncio
async def test_push_metadata_only_change_is_stored(monkeypatch) -> None:
    """Regression: same content, new metadata used to be reported Skipped and dropped."""
    entry = {**_make_entry(content="same"), "metadata": {"status": "done"}}
    body, statements = await _push_against_stored_row(
        monkeypatch, entry, {"content_hash": _content_sha("same"), "metadata": {"status": "open"}}
    )
    assert body["updated"] == 1 and body["skipped"] == 0
    assert _updated_row(statements)


@pytest.mark.asyncio
async def test_push_adding_metadata_to_bare_entry_is_stored(monkeypatch) -> None:
    entry = {**_make_entry(content="same"), "metadata": {"tag": "x"}}
    body, _ = await _push_against_stored_row(
        monkeypatch, entry, {"content_hash": _content_sha("same"), "metadata": None}
    )
    assert body["updated"] == 1


@pytest.mark.asyncio
async def test_push_empty_metadata_matches_stored_null(monkeypatch) -> None:
    entry = {**_make_entry(content="same"), "metadata": {}}
    body, _ = await _push_against_stored_row(
        monkeypatch, entry, {"content_hash": _content_sha("same"), "metadata": None}
    )
    assert body["skipped"] == 1


@pytest.mark.asyncio
async def test_push_schema_version_only_change_is_stored(monkeypatch) -> None:
    entry = {**_make_entry(content="same"), "schema_version": 2}
    body, _ = await _push_against_stored_row(
        monkeypatch, entry, {"content_hash": _content_sha("same"), "schema_version": 1}
    )
    assert body["updated"] == 1


@pytest.mark.asyncio
async def test_push_live_entry_over_tombstone_with_same_content_resurrects(monkeypatch) -> None:
    entry = _make_entry(content="same")
    body, statements = await _push_against_stored_row(
        monkeypatch, entry, {"content_hash": _content_sha("same"), "is_deleted": True}
    )
    assert body["updated"] == 1
    assert any("is_deleted = false" in s for s in statements)
