"""Tests for sync endpoint request validation."""

from __future__ import annotations

import hashlib
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from tests.test_maintenance_postgres import postgres as postgres
from valt.server.middleware.auth import AuthContext
from valt.server.models import SyncIdempotency, User
from valt.server.services.tenant import create_tenant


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
async def test_push_accepts_empty_batch_without_key(sync_client: AsyncClient) -> None:
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={"entries": []},
    )
    assert response.status_code == 200
    assert response.json() == {"created": 0, "updated": 0, "skipped": 0, "deleted": 0}


@pytest.mark.asyncio
async def test_push_rejects_batch_exceeding_1000(sync_client: AsyncClient) -> None:
    """POST /api/v1/sync/push rejects batches with more than 1000 entries."""
    entries = [_make_entry(source_id=f"entry-{i}") for i in range(1001)]
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={"entries": entries},
    )
    assert response.status_code == 422
    (error,) = response.json()["detail"]
    assert error["loc"] == ["body", "entries"]
    assert "max 1000 entries" in error["msg"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value", "suffix", "message"),
    [
        ("producer", "example\x00", ["entries", 1, "producer"], "U+0000"),
        ("kind", "example\x00", ["entries", 1, "kind"], "U+0000"),
        ("source_id", "example\x00", ["entries", 1, "source_id"], "U+0000"),
        ("content", "example\x00", ["entries", 1, "content"], "U+0000"),
        ("metadata", {"list": [{"example\x00": "ok"}]}, ["entries", 1, "metadata"], "U+0000"),
        ("metadata", {"list": [{"example": ["value\x00"]}]}, ["entries", 1, "metadata"], "U+0000"),
        ("idempotency_key", "example\x00", ["idempotency_key"], "U+0000"),
        ("content", "ééa", ["entries", 1, "content"], "4 UTF-8 bytes"),
        ("metadata", {"k": "éa"}, ["entries", 1, "metadata"], "10 compact JSON UTF-8 bytes"),
        ("metadata", {"k": "\ud800"}, ["entries", 1, "metadata"], "UTF-8"),
    ],
)
async def test_push_rejects_invalid_batch_before_push_sql(
    set_sync_limits,
    sync_app: FastAPI,
    sync_client: AsyncClient,
    field: str,
    value: object,
    suffix: list,
    message: str,
) -> None:
    from valt.server.database import get_db

    set_sync_limits(SYNC_MAX_CONTENT_BYTES=4, SYNC_MAX_METADATA_BYTES=10)
    session = _make_mock_db_session()

    async def mock_get_db():
        yield session

    sync_app.dependency_overrides[get_db] = mock_get_db
    first = _make_entry(content="")
    second = _make_entry(source_id="entry-2", content="")
    payload = {"entries": [first, second], "idempotency_key": "example-request"}
    if field == "idempotency_key":
        payload[field] = value
    else:
        second[field] = value

    response = await sync_client.post(
        "/api/v1/sync/push",
        content=json.dumps(payload),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    (error,) = response.json()["detail"]
    assert error["loc"] == ["body", *suffix]
    assert message in error["msg"]
    assert set(error) == {"loc", "msg", "type"}
    session.execute.assert_not_awaited()
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_push_accepts_exact_configured_limits(set_sync_limits, sync_client: AsyncClient) -> None:
    set_sync_limits(SYNC_MAX_BATCH_SIZE=1, SYNC_MAX_CONTENT_BYTES=4, SYNC_MAX_METADATA_BYTES=10)
    entry = {**_make_entry(content="éé"), "metadata": {"k": "é"}}

    response = await sync_client.post("/api/v1/sync/push", json={"entries": [entry]})
    assert response.status_code == 200
    assert response.json()["created"] == 1

    response = await sync_client.post("/api/v1/sync/push", json={"entries": [entry, {**entry, "source_id": "entry-2"}]})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "entries"]


@pytest.mark.asyncio
async def test_push_stores_valid_text_unchanged(sync_app: FastAPI, sync_client: AsyncClient) -> None:
    from valt.server.database import get_db

    session = _make_mock_db_session()

    async def mock_get_db():
        yield session

    sync_app.dependency_overrides[get_db] = mock_get_db
    entry = {
        **_make_entry(source_id="example\x1f1", content="café\n\\u0000"),
        "metadata": {"example\x1f": ["\\u0000", "é"]},
    }
    empty = _make_entry(source_id="example-2", content="")
    response = await sync_client.post("/api/v1/sync/push", json={"entries": [entry, empty]})
    assert response.status_code == 200
    inserts = [call.args[1] for call in session.execute.await_args_list if str(call.args[0]).startswith("INSERT")]
    for expected, params in zip([entry, empty], inserts, strict=True):
        assert params["source_id"] == expected["source_id"]
        assert params["content"] == expected["content"]
    assert json.loads(inserts[0]["metadata"]) == entry["metadata"]


@pytest.mark.asyncio
async def test_push_rejects_entry_missing_producer(sync_client: AsyncClient) -> None:
    """POST /api/v1/sync/push with an entry missing 'producer' returns 422."""
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={"entries": [{"kind": "note", "source_id": "entry-1", "content": "hello"}]},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_push_rejects_entry_missing_kind(sync_client: AsyncClient) -> None:
    """POST /api/v1/sync/push with an entry missing 'kind' returns 422."""
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={"entries": [{"producer": "prod", "source_id": "entry-1", "content": "hello"}]},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_push_rejects_entry_missing_source_id(sync_client: AsyncClient) -> None:
    """POST /api/v1/sync/push with an entry missing 'source_id' returns 422."""
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={"entries": [{"producer": "prod", "kind": "note", "content": "hello"}]},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_push_rejects_entry_missing_content(sync_client: AsyncClient) -> None:
    """POST /api/v1/sync/push with an entry missing 'content' returns 422."""
    response = await sync_client.post(
        "/api/v1/sync/push",
        json={"entries": [{"producer": "prod", "kind": "note", "source_id": "entry-1"}]},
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


def _build_pull_recording_app(calls: list[tuple[str, dict]], highest_seq: int) -> FastAPI:
    """Return a test app whose mock DB records each statement and its parameters and finds no entries."""
    from tests.conftest import create_test_app
    from valt.server.database import get_db
    from valt.server.middleware.auth import get_api_key_auth

    async def mock_execute(query, params=None, *args, **kwargs):
        calls.append((str(query), dict(params or {})))
        result = MagicMock()
        result.scalar_one.return_value = highest_seq
        result.scalar_one_or_none.return_value = "tenant_test"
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


async def _pull_with_recording(query: str, highest_seq: int = 42) -> tuple[int, dict, dict]:
    """Pull through the recording app; return status, body and the entries query parameters."""
    calls: list[tuple[str, dict]] = []
    app = _build_pull_recording_app(calls, highest_seq)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        response = await ac.get(f"/api/v1/sync/pull{query}")
    entry_params = [params for sql, params in calls if "ORDER BY change_seq" in sql]
    return response.status_code, response.json(), entry_params[0] if entry_params else {}


@pytest.mark.asyncio
async def test_pull_default_cursor_is_zero() -> None:
    """GET /api/v1/sync/pull without cursor reads from change_seq 0 with the default limit."""
    status_code, body, params = await _pull_with_recording("")
    assert status_code == 200
    assert body == {"entries": [], "next_cursor": 0, "has_more": False}
    # One extra row is fetched to decide has_more.
    assert params == {"cursor": 0, "limit": 101}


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
async def test_pull_accepts_limit_at_max() -> None:
    """GET /api/v1/sync/pull with limit=1000 queries for up to 1000 entries plus one."""
    status_code, body, params = await _pull_with_recording("?limit=1000&cursor=0")
    assert status_code == 200
    assert body == {"entries": [], "next_cursor": 0, "has_more": False}
    assert params == {"cursor": 0, "limit": 1001}


@pytest.mark.asyncio
async def test_pull_empty_page_keeps_cursor() -> None:
    """GET /api/v1/sync/pull with no newer entries returns the request cursor as next_cursor."""
    status_code, body, params = await _pull_with_recording("?cursor=42")
    assert status_code == 200
    assert body == {"entries": [], "next_cursor": 42, "has_more": False}
    assert params == {"cursor": 42, "limit": 101}


@pytest.mark.asyncio
@pytest.mark.parametrize(("cursor", "highest_seq"), [(43, 42), (1, 0), (2**63, 42)])
async def test_pull_rejects_cursor_ahead_of_tenant(cursor: int, highest_seq: int) -> None:
    status_code, body, params = await _pull_with_recording(f"?cursor={cursor}&kinds=note", highest_seq)
    assert status_code == 409
    assert body == {"error": "stale_cursor", "detail": "Cursor is ahead of the server"}
    assert params == {}


# ---------------------------------------------------------------------------
# GET /api/v1/sync/status - schema validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_requires_auth(client: AsyncClient) -> None:
    """GET /api/v1/sync/status returns 401 without an API key."""
    response = await client.get("/api/v1/sync/status")
    assert response.status_code == 401


def _status_execute(statements: list[str]):
    """Mock db.execute that answers the status queries with fixed aggregates."""

    async def execute(query, *args, **kwargs):
        sql = str(query)
        statements.append(sql)
        result = MagicMock()
        result.scalar_one_or_none.return_value = "tenant_test"
        if "GROUP BY producer" in sql:
            result.mappings.return_value.all.return_value = [{"producer": "example", "cnt": 3}]
        elif "GROUP BY kind" in sql:
            result.mappings.return_value.all.return_value = [{"kind": "task", "cnt": 2}, {"kind": "note", "cnt": 1}]
        elif "MAX(change_seq)" in sql:
            result.scalar.return_value = 9
        else:
            result.scalar.return_value = 3
        return result

    return execute


@pytest.mark.asyncio
async def test_status_returns_entry_aggregates_only() -> None:
    """GET /api/v1/sync/status reports totals, per-producer and per-kind counts and the highest change_seq."""
    from tests.conftest import create_test_app
    from valt.server.database import get_db
    from valt.server.middleware.auth import get_api_key_auth

    statements: list[str] = []
    session = AsyncMock()
    session.execute = _status_execute(statements)

    async def mock_auth() -> AuthContext:
        return AuthContext(tenant_id="tenant-test-123", key_id="testkey123")

    async def mock_get_db():
        yield session

    app = create_test_app()
    app.dependency_overrides[get_api_key_auth] = mock_auth
    app.dependency_overrides[get_db] = mock_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        response = await ac.get("/api/v1/sync/status")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "total_entries": 3,
        "entries_by_producer": {"example": 3},
        "entries_by_kind": {"task": 2, "note": 1},
        "highest_change_seq": 9,
    }
    assert not any("devices" in s for s in statements)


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

    test_app.dependency_overrides[get_api_key_auth] = mock_auth
    test_app.dependency_overrides[get_db] = mock_get_db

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


def _build_recording_app(statements: list[str]) -> FastAPI:
    """Return a test app whose mock DB records every SQL statement it is given.

    No row exists for any (producer, source_id) and no idempotency record exists.
    """
    from tests.conftest import create_test_app
    from valt.server.database import get_db
    from valt.server.middleware.auth import get_api_key_auth

    async def mock_execute(query, *args, **kwargs):
        statements.append(str(query))
        result = MagicMock()
        result.scalar_one_or_none.return_value = None if "sync_idempotency" in str(query) else "tenant_test"
        result.mappings.return_value.first.return_value = None
        return result

    session = AsyncMock()
    session.execute = mock_execute
    session.add = MagicMock()

    async def mock_auth() -> AuthContext:
        return AuthContext(tenant_id="tenant-test-123", key_id="testkey123")

    async def mock_get_db():
        yield session

    app = create_test_app()
    app.dependency_overrides[get_api_key_auth] = mock_auth
    app.dependency_overrides[get_db] = mock_get_db
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("entries", [[], [_make_entry()]], ids=["empty", "nonempty"])
async def test_push_takes_lock_before_idempotency_lookup(entries: list[dict]) -> None:
    """The idempotency lookup must run under the tenant lock.

    Mocked DB: this asserts call ORDER only, it does not exercise a real race.
    """
    statements: list[str] = []
    app = _build_recording_app(statements)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        resp = await ac.post("/api/v1/sync/push", json={"entries": entries, "idempotency_key": "k1"})

    assert resp.status_code == 200, resp.text
    lock_at = next(i for i, s in enumerate(statements) if "pg_advisory_xact_lock" in s)
    idem_at = next(i for i, s in enumerate(statements) if "sync_idempotency" in s)
    assert lock_at < idem_at


@pytest.mark.asyncio
async def test_push_is_unmetered() -> None:
    """Many producers and entries across batches are accepted; no usage counters are written."""
    statements: list[str] = []
    app = _build_recording_app(statements)
    producers = ["producer-a", "producer-b", "producer-c"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        for batch in range(2):
            entries = [
                _make_entry(producer=producers[i % 3], source_id=f"pd-{batch}-{i}", content="x" * 100)
                for i in range(1000)
            ]
            resp = await ac.post("/api/v1/sync/push", json={"entries": entries})
            assert resp.status_code == 200, resp.text
            assert resp.json()["created"] == 1000

    assert not any(s.lstrip().startswith("UPDATE tenants") for s in statements)
    assert not any("entry_count" in s or "storage_bytes" in s or "octet_length" in s for s in statements)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", "k" * 256])
@pytest.mark.parametrize("key_location", ["header", "body"])
async def test_push_rejects_invalid_idempotency_key(sync_client: AsyncClient, key: str, key_location: str) -> None:
    payload = {"entries": []}
    headers = {}
    if key_location == "header":
        headers["Idempotency-Key"] = key
        location = ["header", "Idempotency-Key"]
    else:
        payload["idempotency_key"] = key
        location = ["body", "idempotency_key"]
    response = await sync_client.post(
        "/api/v1/sync/push",
        headers=headers,
        json=payload,
    )
    assert response.status_code == 422
    (error,) = response.json()["detail"]
    assert error["loc"] == location
    assert "input" not in error


@pytest.mark.asyncio
async def test_push_rejects_conflicting_idempotency_keys(sync_client: AsyncClient) -> None:
    response = await sync_client.post(
        "/api/v1/sync/push",
        headers={"Idempotency-Key": "example-header"},
        json={"entries": [], "idempotency_key": "example-body"},
    )
    assert response.status_code == 422
    (error,) = response.json()["detail"]
    assert error["loc"] == ["header", "Idempotency-Key"]


# ---------------------------------------------------------------------------
# POST /api/v1/sync/push - change detection against the stored row
# ---------------------------------------------------------------------------


def _content_sha(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


async def _push_against_stored_row(
    monkeypatch, entry: dict, stored: dict, *, updates: list[dict] | None = None
) -> tuple[dict, list[str]]:
    """Push one entry while the DB already holds ``stored`` for its (producer, source_id).

    Returns the response body and the SQL statements that ran, so a test can see
    whether the row was updated.
    """
    from tests.conftest import create_test_app
    from valt.server.database import get_db
    from valt.server.middleware.auth import get_api_key_auth

    statements: list[str] = []
    row = {
        "id": "row-1",
        "kind": "note",
        "version": 1,
        "is_deleted": False,
        "schema_version": 1,
        "metadata_matches": True,
        **stored,
    }

    async def mock_execute(query, *args, **kwargs):
        sql = str(query)
        statements.append(sql)
        if updates is not None and sql.startswith("UPDATE"):
            updates.append(args[0])
        result = MagicMock()
        result.scalar_one_or_none.return_value = "tenant_test"
        result.mappings.return_value.first.return_value = row if "SELECT id, content_hash" in sql else None
        return result

    session = AsyncMock()
    session.execute = mock_execute
    session.add = MagicMock()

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
    body, statements = await _push_against_stored_row(monkeypatch, entry, {"content_hash": _content_sha("same")})
    assert body == {"created": 0, "updated": 0, "skipped": 1, "deleted": 0}
    assert not _updated_row(statements)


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored_deleted", "incoming_deleted", "result"),
    [(False, False, "updated"), (False, True, "deleted"), (True, False, "updated"), (True, True, "skipped")],
)
async def test_push_kind_change_for_existing_entry(
    monkeypatch, stored_deleted: bool, incoming_deleted: bool, result: str
) -> None:
    entry = {**_make_entry(kind="task", content="same"), "is_deleted": incoming_deleted}
    stored = {"content_hash": _content_sha("same"), "is_deleted": stored_deleted}
    updates: list[dict] = []
    body, statements = await _push_against_stored_row(monkeypatch, entry, stored, updates=updates)

    assert body == {count: int(count == result) for count in ("created", "updated", "skipped", "deleted")}
    if result == "skipped":
        assert not updates
        return

    (sql,) = (statement for statement in statements if statement.startswith("UPDATE"))
    (params,) = updates
    assert "kind = :kind" in sql
    assert "change_seq = nextval(" in sql
    assert params["kind"] == "task"
    if result == "updated":
        assert "version = :version" in sql
        assert "is_deleted = false" in sql
        assert params["version"] == 2
        repeat, _ = await _push_against_stored_row(
            monkeypatch, entry, {**stored, "kind": params["kind"], "is_deleted": False, "version": params["version"]}
        )
        assert repeat == {"created": 0, "updated": 0, "skipped": 1, "deleted": 0}
    else:
        assert "is_deleted = true" in sql
        assert "version = :version" in sql
        assert params["version"] == 2
        assert "content = " not in sql
        assert "content_hash = " not in sql


# ---------------------------------------------------------------------------
# Push tests against disposable PostgreSQL (VALT_TEST_DATABASE_URL)
# ---------------------------------------------------------------------------


@pytest.fixture
async def postgres_sync(postgres, app, client):
    from valt.server.database import get_db
    from valt.server.middleware.auth import get_api_key_auth

    sessions, _ = postgres
    async with sessions.begin() as db:
        owner = User(email="user@example.test", hashed_password="example-password-hash")
        db.add(owner)
        await db.flush()
        tenant = await create_tenant(db, owner.id, "Example", "example")

    async def get_session():
        async with sessions() as db:
            yield db

    async def get_auth():
        return AuthContext(tenant_id=tenant.id, key_id="example")

    app.dependency_overrides[get_db] = get_session
    app.dependency_overrides[get_api_key_auth] = get_auth
    return client, sessions, tenant.schema_name


async def _stored_entry(sessions, schema: str, source_id: str):
    async with sessions() as db:
        result = await db.execute(
            text(f"SELECT * FROM {schema}.entries WHERE source_id = :source_id"), {"source_id": source_id}
        )
        return dict(result.mappings().one())


@pytest.mark.asyncio
async def test_push_compares_metadata_as_jsonb(postgres_sync) -> None:
    client, sessions, schema = postgres_sync
    cases = [
        ({"value": True}, {"value": 1}, True),
        ({"value": 0}, {"value": False}, True),
        ({"items": [{"values": [False, True]}]}, {"items": [{"values": [0.0, 1.0]}]}, True),
        ({"items": [{"value": None}]}, {"items": [{"value": {}}]}, True),
        ({"status": "open"}, {"status": "done"}, True),
        (None, {"tag": "example"}, True),
        ({"items": [{"value": True, "count": 1}]}, {"items": [{"count": 1.0, "value": True}]}, False),
        ({"items": [1, 2]}, {"items": [2, 1]}, True),
        (None, {}, False),
        ({}, None, False),
    ]
    entries = [_make_entry(source_id=f"example-{i}") for i in range(len(cases))]
    initial = [{**entry, "metadata": old} for entry, (old, _, _) in zip(entries, cases, strict=True)]
    created = await client.post("/api/v1/sync/push", json={"entries": initial})
    assert created.status_code == 200, created.text
    assert created.json()["created"] == len(cases)

    for entry, (old, new, changed) in zip(entries, cases, strict=True):
        response = await client.post("/api/v1/sync/push", json={"entries": [{**entry, "metadata": new}]})
        assert response.status_code == 200, response.text
        assert response.json() == {"created": 0, "updated": int(changed), "skipped": int(not changed), "deleted": 0}
        row = await _stored_entry(sessions, schema, entry["source_id"])
        # JSON serialization keeps booleans distinct from equal-valued Python numbers.
        assert json.dumps(row["metadata"], sort_keys=True) == json.dumps(
            (new if changed else old) or None, sort_keys=True
        )
        assert row["version"] == 1 + int(changed)


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_first", [True, False])
async def test_push_empty_and_nonempty_batches_share_idempotency_scope(postgres_sync, empty_first: bool) -> None:
    client, sessions, _ = postgres_sync
    empty = {"entries": []}
    nonempty = {"entries": [_make_entry()]}
    first, different = (empty, nonempty) if empty_first else (nonempty, empty)
    headers = {"Idempotency-Key": "example-request"}

    response = await client.post("/api/v1/sync/push", headers=headers, json=first)
    assert response.status_code == 200, response.text
    expected = {"created": int(not empty_first), "updated": 0, "skipped": 0, "deleted": 0}
    assert response.json() == expected
    async with sessions() as db:
        record = (await db.scalars(select(SyncIdempotency))).one()
        assert record.idempotency_key == "example-request"
        assert record.response_json == expected
        assert record.request_hash == _compute_request_hash(first["entries"])

    replay = await client.post("/api/v1/sync/push", headers=headers, json=first)
    assert replay.status_code == 200, replay.text
    assert replay.json() == expected
    replay = await client.post("/api/v1/sync/push", json={**first, "idempotency_key": "example-request"})
    assert replay.status_code == 200, replay.text
    assert replay.json() == expected
    conflict = await client.post("/api/v1/sync/push", headers=headers, json=different)
    assert conflict.status_code == 409


@pytest.mark.asyncio
async def test_push_tombstone_row_bookkeeping(postgres_sync) -> None:
    client, sessions, schema = postgres_sync
    live = _make_entry(source_id="example-live", content="original content")
    response = await client.post("/api/v1/sync/push", json={"entries": [live]})
    assert response.status_code == 200, response.text
    original = await _stored_entry(sessions, schema, live["source_id"])
    assert original["deleted_at"] is None

    tombstone = {**live, "kind": "task", "content": "", "is_deleted": True}
    new_tombstone = {**tombstone, "source_id": "example-new"}
    response = await client.post("/api/v1/sync/push", json={"entries": [tombstone, new_tombstone]})
    assert response.status_code == 200, response.text
    assert response.json() == {"created": 0, "updated": 0, "skipped": 0, "deleted": 2}

    deleted = await _stored_entry(sessions, schema, live["source_id"])
    assert deleted["id"] == original["id"]
    assert deleted["kind"] == "task"
    assert deleted["content"] == "original content"
    assert deleted["content_hash"] == original["content_hash"] == _content_sha("original content")
    assert deleted["version"] == original["version"] + 1
    assert deleted["change_seq"] > original["change_seq"]
    assert deleted["is_deleted"] is True
    assert deleted["deleted_at"] is not None

    inserted = await _stored_entry(sessions, schema, new_tombstone["source_id"])
    assert inserted["is_deleted"] is True
    assert inserted["deleted_at"] is not None
    assert inserted["version"] == 1
    assert inserted["content"] == ""
    assert inserted["content_hash"] == _content_sha("")
    assert inserted["change_seq"] > deleted["change_seq"]

    retry = {**tombstone, "kind": "other", "content": "different content"}
    response = await client.post("/api/v1/sync/push", json={"entries": [retry, new_tombstone]})
    assert response.status_code == 200, response.text
    assert response.json() == {"created": 0, "updated": 0, "skipped": 2, "deleted": 0}
    assert await _stored_entry(sessions, schema, live["source_id"]) == deleted
    assert await _stored_entry(sessions, schema, new_tombstone["source_id"]) == inserted
