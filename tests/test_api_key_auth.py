from __future__ import annotations

import asyncio
from threading import Event
from unittest.mock import AsyncMock, Mock

import bcrypt
import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.database import get_api_key_session_factory, get_db
from valt.server.models import ApiKey

HEADERS = {"Authorization": "Bearer vlt_example_secret"}
PULL = "/api/v1/sync/pull"


@pytest.fixture
def api_key():
    return ApiKey(
        id="example-key",
        key_id="example",
        key_hash=bcrypt.hashpw(b"secret", bcrypt.gensalt(rounds=4)).decode(),
        tenant_id="example-tenant",
        is_active=True,
    )


@pytest.fixture
def auth_db(app, api_key):
    session = AsyncMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    session.execute.side_effect = [
        Mock(scalar_one_or_none=Mock(return_value=api_key)),
        Mock(scalar_one_or_none=Mock(return_value=api_key.tenant_id)),
    ]

    async def auth_session_factory():
        return Mock(return_value=session)

    app.dependency_overrides[get_api_key_session_factory] = auth_session_factory
    return session


@pytest.fixture
def handler_db(app, auth_db):
    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = Mock(
        **{
            "scalar_one_or_none.return_value": "tenant_example",
            "scalar.return_value": 0,
            "mappings.return_value.all.return_value": [],
        }
    )

    async def handler_session():
        auth_db.commit.assert_awaited_once()
        auth_db.__aexit__.assert_awaited_once()
        return session

    app.dependency_overrides[get_db] = handler_session
    return session


@pytest.mark.parametrize("path", [PULL, "/api/v1/sync/status", "/api/v1/search?q=example"])
async def test_get_persists_key_usage(client, auth_db, handler_db, path):
    response = await client.get(path, headers=HEADERS)

    assert response.status_code == 200
    assert auth_db.execute.await_count == 2
    statement = auth_db.execute.await_args_list[1].args[0]
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "UPDATE api_keys SET last_used_at=greatest(api_keys.last_used_at," in sql
    assert "WHERE api_keys.id =" in sql
    assert "AND api_keys.is_active IS true" in sql
    assert "AND api_keys.key_hash =" in sql
    auth_db.commit.assert_awaited_once()
    handler_db.execute.assert_awaited()
    handler_db.commit.assert_not_awaited()


async def test_bcrypt_verification_leaves_event_loop_free(client, auth_db, handler_db, monkeypatch):
    loop = asyncio.get_running_loop()
    verification_started = asyncio.Event()
    release_verifier = Event()

    def block_until_loop_progresses(secret: bytes, key_hash: bytes) -> bool:
        loop.call_soon_threadsafe(verification_started.set)
        assert release_verifier.wait(timeout=5), "the event loop stalled during verification"
        return True

    async def release_from_loop() -> None:
        await asyncio.wait_for(verification_started.wait(), timeout=5)
        release_verifier.set()

    monkeypatch.setattr(bcrypt, "checkpw", block_until_loop_progresses)
    response, _ = await asyncio.gather(client.get(PULL, headers=HEADERS), release_from_loop())

    assert response.status_code == 200


async def test_revoked_key_gets_no_usage_update(client, auth_db, handler_db):
    auth_db.execute.side_effect = [Mock(scalar_one_or_none=Mock(return_value=None))]

    response = await client.get(PULL, headers=HEADERS)

    assert response.status_code == 401
    auth_db.execute.assert_awaited_once()
    lookup = auth_db.execute.await_args.args[0]
    assert "api_keys.is_active IS true" in str(lookup.compile(dialect=postgresql.dialect()))
    auth_db.commit.assert_not_awaited()
    handler_db.execute.assert_not_awaited()


@pytest.mark.parametrize("secret", ["wrong", "x" * 73])
async def test_invalid_secret_gets_no_usage_update(client, auth_db, handler_db, secret):
    response = await client.get(PULL, headers={"Authorization": f"Bearer vlt_example_{secret}"})

    assert response.status_code == 401
    auth_db.execute.assert_awaited_once()
    auth_db.commit.assert_not_awaited()
    handler_db.execute.assert_not_awaited()


async def test_revocation_during_verification_rejects_request(client, auth_db, handler_db, api_key):
    auth_db.execute.side_effect = [
        Mock(scalar_one_or_none=Mock(return_value=api_key)),
        Mock(scalar_one_or_none=Mock(return_value=None)),
    ]

    response = await client.get(PULL, headers=HEADERS)

    assert response.status_code == 401
    assert auth_db.execute.await_count == 2
    auth_db.commit.assert_not_awaited()
    handler_db.execute.assert_not_awaited()
