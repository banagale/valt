"""Account profile, metadata export and deactivation tests."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, Mock

import bcrypt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import create_test_app
from valt.server.database import get_db
from valt.server.middleware.jwt_auth import CurrentUser, get_current_user
from valt.server.models import Tenant, User

PASSWORD = "correct-horse-battery"
ORIGIN = {"Origin": "http://testserver"}
NON_EXPORT_FIELDS = ("placeholder-password-hash", "placeholder-key-secret", "tenant_example")


def _app(*, export_fixture: bool = False) -> FastAPI:
    """Test app whose DB returns one user and one tenant, chosen by the queried table."""
    user = MagicMock(spec=User)
    user.id = "user-1"
    user.email = "user@example.test"
    user.is_active = True
    user.is_verified = False
    user.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    user.hashed_password = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()

    # spec=Tenant: reading a column the model no longer has raises AttributeError.
    tenant = MagicMock(spec=Tenant)
    tenant.id = "tenant-1"
    tenant.name = "Example"
    tenant.slug = "example"
    if export_fixture:
        user.hashed_password, api_key, tenant.schema_name = NON_EXPORT_FIELDS
        tenant.api_keys = [Mock(key_hash=api_key)]

    async def execute(query, *args, **kwargs):
        result = MagicMock()
        result.scalar_one_or_none.return_value = tenant if "FROM tenants" in str(query) else user
        return result

    session = AsyncMock()
    session.execute = execute

    async def override_get_db():
        yield session

    async def override_user() -> CurrentUser:
        return CurrentUser(user_id="user-1", tenant_id="tenant-1", email=user.email)

    app = create_test_app()
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_user
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


EXPECTED_TENANT = {"name": "Example", "slug": "example"}


@pytest.mark.asyncio
async def test_get_account_tenant_has_name_and_slug_only() -> None:
    async with _client(_app()) as ac:
        resp = await ac.get("/api/v1/account")
    assert resp.status_code == 200, resp.text
    assert resp.json()["tenant"] == EXPECTED_TENANT


@pytest.mark.asyncio
async def test_patch_account_tenant_has_name_and_slug_only() -> None:
    async with _client(_app()) as ac:
        resp = await ac.patch("/api/v1/account", json={"current_password": PASSWORD}, headers=ORIGIN)
    assert resp.status_code == 200, resp.text
    assert resp.json()["tenant"] == EXPECTED_TENANT


@pytest.mark.asyncio
async def test_export_has_only_allowlisted_metadata() -> None:
    async with _client(_app(export_fixture=True)) as ac:
        resp = await ac.get("/api/v1/account/export")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"account", "exported_at"}
    assert datetime.fromisoformat(body["exported_at"]).tzinfo is not None
    assert body["account"] == {
        "id": "user-1",
        "email": "user@example.test",
        "is_active": True,
        "is_verified": False,
        "created_at": "2026-01-01T00:00:00Z",
        "tenant": EXPECTED_TENANT,
    }
    assert all(sentinel not in resp.text for sentinel in NON_EXPORT_FIELDS)


@pytest.mark.asyncio
async def test_delete_account_deactivates_all_tenants_in_one_commit(app: FastAPI, client: AsyncClient) -> None:
    session = AsyncMock(spec=AsyncSession)
    tenants = [Mock(id="tenant-1", slug="example-one"), Mock(id="tenant-2", slug="example-two")]
    session.execute.side_effect = [
        Mock(scalar_one_or_none=Mock(return_value="user-1")),
        Mock(),
        Mock(all=Mock(return_value=tenants)),
        Mock(),
        Mock(),
        Mock(scalar_one_or_none=Mock(return_value=None)),
    ]

    async def get_session() -> AsyncSession:
        return session

    async def get_user() -> CurrentUser:
        return CurrentUser(user_id="user-1", tenant_id="tenant-1", email="user@example.test")

    app.dependency_overrides[get_db] = get_session
    app.dependency_overrides[get_current_user] = get_user

    forbidden = await client.delete("/api/v1/account", headers={"Origin": "https://example.com"})
    assert forbidden.status_code == 403
    session.execute.assert_not_awaited()

    response = await client.delete("/api/v1/account", headers=ORIGIN)
    assert response.status_code == 200
    assert response.json()["message"].startswith("Account deactivated.")
    statements = [call.args[0] for call in session.execute.await_args_list]
    assert "FOR UPDATE" in str(statements[0])
    for statement, table in zip(statements[1:4], ("users", "tenants", "api_keys"), strict=True):
        assert str(statement).startswith(f"UPDATE {table} SET is_active=")
        assert statement.compile().params["is_active"] is False
    assert statements[3].compile().params["tenant_id_1"] == ["tenant-1", "tenant-2"]
    records = session.add_all.call_args.args[0]
    assert [(record.original_tenant_id, record.owner_id) for record in records] == [
        ("tenant-1", "user-1"),
        ("tenant-2", "user-1"),
    ]

    repeat = await client.delete("/api/v1/account", headers=ORIGIN)
    assert repeat.status_code == 401
    session.add_all.assert_called_once()
    session.commit.assert_awaited_once()
