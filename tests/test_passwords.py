"""Password length policy: 8 to 72 UTF-8 bytes, never a 500.

bcrypt >= 5 raises ValueError for inputs over 72 bytes. These tests use real
bcrypt (no patching) so an unguarded call would surface as an exception.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import bcrypt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from tests.conftest import create_test_app
from valt.server.database import get_db
from valt.server.middleware.jwt_auth import CurrentUser, get_current_user
from valt.server.services.passwords import password_problem, verify_password

TOO_LONG = "x" * 73
# 25 characters but 75 bytes: the limit is bytes, not characters.
TOO_LONG_MULTIBYTE = "€" * 25
ORIGIN = {"Origin": "http://testserver"}


def _app_with_user(password: str = "correct-horse-battery") -> FastAPI:
    """Test app whose DB returns one user for every query."""
    user = MagicMock()
    user.id = "user-1"
    user.email = "someone@example.com"
    user.is_active = True
    user.hashed_password = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()
    result = MagicMock()
    result.scalar_one_or_none.return_value = user
    session = AsyncMock()
    session.execute.return_value = result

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


def test_password_problem_bounds() -> None:
    assert password_problem("x" * 7) is not None
    assert password_problem("x" * 8) is None
    assert password_problem("x" * 72) is None
    assert password_problem(TOO_LONG) is not None
    assert password_problem(TOO_LONG_MULTIBYTE) is not None


def test_verify_password_oversize_is_false_not_error() -> None:
    hashed = bcrypt.hashpw(b"whatever-pw", bcrypt.gensalt(rounds=4)).decode()
    assert verify_password(TOO_LONG, hashed) is False
    assert verify_password("whatever-pw", hashed) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("password", [TOO_LONG, TOO_LONG_MULTIBYTE, "short"])
async def test_api_register_rejects_bad_length(password: str) -> None:
    async with _client(create_test_app()) as ac:
        resp = await ac.post(
            "/api/v1/auth/register",
            json={"email": "new@example.com", "password": password},
        )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_api_login_oversize_password_is_401() -> None:
    async with _client(_app_with_user()) as ac:
        resp = await ac.post(
            "/api/v1/auth/login",
            json={"email": "someone@example.com", "password": TOO_LONG},
        )
    assert resp.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["", "short", TOO_LONG])
async def test_patch_account_rejects_bad_new_password(password: str) -> None:
    async with _client(_app_with_user()) as ac:
        resp = await ac.patch(
            "/api/v1/account",
            json={"password": password, "current_password": "correct-horse-battery"},
            headers=ORIGIN,
        )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_patch_account_oversize_current_password_is_403() -> None:
    async with _client(_app_with_user()) as ac:
        resp = await ac.patch(
            "/api/v1/account",
            json={"current_password": TOO_LONG},
            headers=ORIGIN,
        )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_dashboard_register_rejects_oversize_password() -> None:
    async with _client(_app_with_user()) as ac:
        resp = await ac.post(
            "/cloud/register",
            data={
                "email": "new@example.com",
                "password": TOO_LONG,
                "confirm_password": TOO_LONG,
            },
            headers=ORIGIN,
        )
    assert resp.status_code == 400
    assert "at most 72" in resp.text


@pytest.mark.asyncio
async def test_dashboard_login_oversize_password_is_401() -> None:
    async with _client(_app_with_user()) as ac:
        resp = await ac.post(
            "/cloud/login",
            data={"email": "someone@example.com", "password": TOO_LONG},
            headers=ORIGIN,
        )
    assert resp.status_code == 401
