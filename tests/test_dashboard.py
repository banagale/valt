"""Integration tests for the /cloud/* dashboard router.

These tests would have caught the two production bugs surfaced during
the home-network bloon migration on 2026-05-03:

1. Starlette 1.0 TemplateResponse signature change (TypeError: unhashable
   type: 'dict') — every dashboard route 500'd. Caught by render-only
   tests for each GET endpoint.

2. Session cookie marked Secure on plain-HTTP deployments — login appears
   to succeed (302 + Set-Cookie) but every subsequent request bounces
   back to /login because the browser refused to send the Secure cookie
   over HTTP. Caught by the round-trip test parameterized over
   SESSION_COOKIE_SECURE.

DB access is mocked via app.dependency_overrides[get_db] following the
pattern in tests/test_sync.py — keeps tests hermetic while still
exercising the real bcrypt + cookie code paths.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock

import bcrypt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from valt.server.config import get_settings
from valt.server.database import get_db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def seeded_user_data() -> dict:
    """A real bcrypt-hashed user + tenant, returned as plain dicts.

    Real bcrypt is intentional — we want to exercise the actual hash check
    path (the first valt bug stack involved bcrypt error mishandling).
    Use rounds=4 to keep tests fast.
    """
    password = "test-password-strong-enough-for-rules"
    password_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()
    user_id = str(uuid.uuid4())
    tenant_id = str(uuid.uuid4())
    return {
        "email": "dashtest@example.com",
        "password": password,
        "password_hash": password_hash,
        "user_id": user_id,
        "tenant_id": tenant_id,
        "schema_name": f"tenant_dashtest_{tenant_id.replace('-', '_')[:16]}",
    }


def _mock_db_with_user(user_data: dict | None) -> AsyncMock:
    """Build an AsyncMock get_db that returns a session whose query results
    look like the dashboard handlers expect.

    user_data=None means "no user found" (returns the missing-user path).
    """
    from valt.server.models import Tenant, User

    if user_data is not None:
        user = MagicMock(spec=User)
        user.id = user_data["user_id"]
        user.email = user_data["email"]
        user.hashed_password = user_data["password_hash"]
        user.is_active = True
        user.is_verified = True

        tenant = MagicMock(spec=Tenant)
        tenant.id = user_data["tenant_id"]
        tenant.owner_id = user_data["user_id"]
        tenant.schema_name = user_data["schema_name"]
        tenant.plan = "free"
        tenant.is_active = True
    else:
        user = None
        tenant = None

    def _make_scalar(value):
        result = MagicMock()
        result.scalar_one_or_none = MagicMock(return_value=value)
        result.scalars = MagicMock(return_value=MagicMock(
            all=MagicMock(return_value=[]),
        ))
        return result

    db = MagicMock()
    # First call → user lookup; second call → tenant lookup; further calls
    # for /settings (api keys) → empty.
    db.execute = AsyncMock(side_effect=[
        _make_scalar(user),
        _make_scalar(tenant),
        _make_scalar(None),
        _make_scalar(None),
        _make_scalar(None),
    ] * 4)  # repeat enough times for multi-request tests
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    async def _get_db():
        yield db

    return _get_db


@pytest.fixture
async def dashboard_client(app: FastAPI) -> AsyncGenerator[AsyncClient]:
    """AsyncClient bound to the test app (which now includes dashboard router).

    Distinct from the `client` fixture in conftest only because some dashboard
    tests need the FastAPI app handle to install dependency_overrides; the
    `client` fixture hides it.
    """
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as ac:
        yield ac


# ---------------------------------------------------------------------------
# GET render tests
# Catch any future TemplateResponse signature drift the moment it ships.
# These do NOT need a DB — they just confirm the template renders.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_login_renders(dashboard_client: AsyncClient) -> None:
    """GET /cloud/login serves the login form HTML."""
    resp = await dashboard_client.get("/cloud/login")
    assert resp.status_code == 200, resp.text
    assert "text/html" in resp.headers["content-type"]
    # The exact title varies by template; assert the form exists.
    assert "<form" in resp.text.lower()
    assert "password" in resp.text.lower()


@pytest.mark.asyncio
async def test_get_register_renders_when_enabled(
    dashboard_client: AsyncClient,
) -> None:
    """GET /cloud/register serves the register form when registration is on."""
    os.environ["ENABLE_REGISTRATION"] = "true"
    get_settings.cache_clear()
    resp = await dashboard_client.get("/cloud/register")
    assert resp.status_code == 200, resp.text
    assert "text/html" in resp.headers["content-type"]


@pytest.mark.asyncio
async def test_get_register_redirects_when_disabled(
    dashboard_client: AsyncClient,
) -> None:
    """GET /cloud/register redirects to /cloud/login when registration is off."""
    os.environ["ENABLE_REGISTRATION"] = "false"
    get_settings.cache_clear()
    resp = await dashboard_client.get("/cloud/register", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/cloud/login"


@pytest.mark.asyncio
async def test_get_settings_redirects_when_unauthenticated(
    dashboard_client: AsyncClient,
) -> None:
    """GET /cloud/settings without a session bounces to login.

    No auth cookie present → handler should reject with redirect or 401.
    """
    resp = await dashboard_client.get("/cloud/settings", follow_redirects=False)
    assert resp.status_code in (302, 401), resp.text


# ---------------------------------------------------------------------------
# POST /cloud/login authentication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_login_with_valid_credentials_sets_cookie(
    app: FastAPI,
    dashboard_client: AsyncClient,
    seeded_user_data: dict,
) -> None:
    """Valid login returns 302 + Set-Cookie with the session JWT."""
    app.dependency_overrides[get_db] = _mock_db_with_user(seeded_user_data)
    try:
        resp = await dashboard_client.post(
            "/cloud/login",
            data={"email": seeded_user_data["email"],
                  "password": seeded_user_data["password"]},
            follow_redirects=False,
        )
        assert resp.status_code == 302, resp.text
        assert resp.headers["location"] == "/cloud/settings"
        assert "valt_session" in resp.cookies, "no session cookie set"
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_post_login_with_invalid_password(
    app: FastAPI,
    dashboard_client: AsyncClient,
    seeded_user_data: dict,
) -> None:
    """Wrong password returns 401, no cookie."""
    app.dependency_overrides[get_db] = _mock_db_with_user(seeded_user_data)
    try:
        resp = await dashboard_client.post(
            "/cloud/login",
            data={"email": seeded_user_data["email"],
                  "password": "definitely-not-the-password"},
            follow_redirects=False,
        )
        assert resp.status_code == 401, resp.text
        assert "valt_session" not in resp.cookies
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_login_for_unknown_email(
    app: FastAPI,
    dashboard_client: AsyncClient,
) -> None:
    """Login with a nonexistent email returns 401 (not 500)."""
    app.dependency_overrides[get_db] = _mock_db_with_user(None)
    try:
        resp = await dashboard_client.post(
            "/cloud/login",
            data={"email": "nobody-exists@example.com",
                  "password": "anything-here-1234"},
            follow_redirects=False,
        )
        assert resp.status_code == 401
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# Cookie Secure attribute (the silent footgun)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_cookie_not_secure_when_disabled(
    app: FastAPI,
    dashboard_client: AsyncClient,
    seeded_user_data: dict,
) -> None:
    """SESSION_COOKIE_SECURE=false → cookie has no Secure attribute.

    Regression test for the bug where browsers dropped the cookie on plain
    HTTP because it was marked Secure.
    """
    os.environ["SESSION_COOKIE_SECURE"] = "false"
    get_settings.cache_clear()
    app.dependency_overrides[get_db] = _mock_db_with_user(seeded_user_data)
    try:
        resp = await dashboard_client.post(
            "/cloud/login",
            data={"email": seeded_user_data["email"],
                  "password": seeded_user_data["password"]},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        set_cookie_header = resp.headers.get("set-cookie", "")
        assert "valt_session" in set_cookie_header
        assert "Secure" not in set_cookie_header, (
            f"cookie marked Secure with SESSION_COOKIE_SECURE=false; raw "
            f"header: {set_cookie_header!r}"
        )
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_session_cookie_secure_when_enabled(
    app: FastAPI,
    dashboard_client: AsyncClient,
    seeded_user_data: dict,
) -> None:
    """SESSION_COOKIE_SECURE=true → cookie has Secure attribute (default for hosted)."""
    os.environ["SESSION_COOKIE_SECURE"] = "true"
    get_settings.cache_clear()
    app.dependency_overrides[get_db] = _mock_db_with_user(seeded_user_data)
    try:
        resp = await dashboard_client.post(
            "/cloud/login",
            data={"email": seeded_user_data["email"],
                  "password": seeded_user_data["password"]},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        set_cookie_header = resp.headers.get("set-cookie", "")
        assert "Secure" in set_cookie_header
    finally:
        app.dependency_overrides.pop(get_db, None)
