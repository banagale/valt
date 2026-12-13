"""Account API responses: tenant name and slug, nothing billing-related."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import bcrypt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from tests.conftest import create_test_app
from valt.server.database import get_db
from valt.server.middleware.jwt_auth import CurrentUser, get_current_user
from valt.server.models import Tenant, User

PASSWORD = "correct-horse-battery"
ORIGIN = {"Origin": "http://testserver"}


def _app() -> FastAPI:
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
async def test_export_tenant_has_name_and_slug_only() -> None:
    async with _client(_app()) as ac:
        resp = await ac.get("/api/v1/account/export")
    assert resp.status_code == 200, resp.text
    assert resp.json()["account"]["tenant"] == EXPECTED_TENANT
