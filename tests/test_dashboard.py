"""Integration tests for the /cloud/* dashboard router.

These tests would have caught the two production bugs surfaced during
a production data migration:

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
from collections.abc import AsyncGenerator, Callable, Generator
from typing import Any, cast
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


@pytest.fixture(autouse=True)
def _restore_dashboard_settings_env() -> Generator[None]:
    """Snapshot/restore env vars dashboard tests mutate.

    Several tests set SESSION_COOKIE_SECURE / REGISTRATION_ENABLED via
    os.environ and rely on get_settings.cache_clear() to refresh. Without
    restoration this leaks across tests and creates order-dependent
    failures, especially under --random-order or repeat runs.
    """
    keys = ("REGISTRATION_ENABLED", "SESSION_COOKIE_SECURE")
    previous = {key: os.environ.get(key) for key in keys}
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        get_settings.cache_clear()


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


def _build_user_and_tenant(user_data: dict | None) -> tuple[object | None, object | None]:
    from valt.server.models import Tenant, User

    if user_data is None:
        return None, None
    user = MagicMock(spec=User)
    user.id = user_data["user_id"]
    user.email = user_data["email"]
    user.hashed_password = user_data["password_hash"]
    user.is_active = True
    user.is_verified = True
    user.token_version = 0
    tenant = MagicMock(spec=Tenant)
    tenant.id = user_data["tenant_id"]
    tenant.owner_id = user_data["user_id"]
    tenant.schema_name = user_data["schema_name"]
    tenant.is_active = True
    return user, tenant


def _make_scalar(value):
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=value)
    result.scalars = MagicMock(
        return_value=MagicMock(
            all=MagicMock(return_value=[]),
        )
    )
    # For the new _get_optional_user query that uses .one_or_none() on a join.
    result.one_or_none = MagicMock(
        return_value=value if value is None else (value, getattr(value, "_paired_tenant", None))
    )
    return result


def _mock_db_with_user(user_data: dict | None) -> Callable:
    """get_db override that yields a session shaped for the LOGIN flow only.

    Use this for tests that POST /cloud/login once. The login handler does:
      1. SELECT User by email     -> user (or None)
      2. SELECT Tenant by owner   -> tenant (or None)

    Tests that follow the cookie back to /cloud/settings need
    `_mock_db_for_login_then_settings` instead, which models the
    additional queries the protected page makes.
    """
    user, tenant = _build_user_and_tenant(user_data)
    db = MagicMock()
    side_effects: list = [_make_scalar(user), _make_scalar(tenant)]
    # Pad with empty results in case the handler does extra queries.
    side_effects.extend([_make_scalar(None)] * 8)
    db.execute = AsyncMock(side_effect=side_effects)
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    async def _get_db():
        yield db

    return _get_db


def _mock_db_for_login_then_settings(user_data: dict) -> Callable:
    """get_db override that supports the full POST /cloud/login → GET /cloud/settings round trip.

    Two distinct request lifecycles share the SAME mock session because
    httpx + ASGITransport runs them sequentially. The mock must serve:

      Request 1 (POST /cloud/login):
        1. SELECT User by email           -> user
        2. SELECT Tenant by owner_id      -> tenant

      Request 2 (GET /cloud/settings):
        3. _get_optional_user JOIN query  -> (user, tenant)  (returned via .one_or_none())
        4. SELECT ApiKey list             -> []

    A pair-shaped sentinel is used for query #3 because the patched
    _get_optional_user uses .one_or_none() and expects a tuple. We attach
    the tenant to the user object so _make_scalar can build the right
    return shape.
    """
    user, tenant = _build_user_and_tenant(user_data)
    if user is not None:
        user._paired_tenant = tenant  # consumed by _make_scalar.one_or_none

    db = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _make_scalar(user),  # request 1, query 1: login user lookup
            _make_scalar(tenant),  # request 1, query 2: tenant lookup
            _make_scalar(user),  # request 2, query 1: session user lookup
            _make_scalar(tenant),  # request 2, query 2: session tenant lookup
            _make_scalar(None),  # request 2, query 3: api keys SELECT (empty list)
            _make_scalar(None),  # safety pad
            _make_scalar(None),
        ]
    )
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    async def _get_db():
        yield db

    return _get_db


def _mock_db_for_login_then_create_api_key(user_data: dict) -> Callable:
    """get_db override for the POST /cloud/login → POST /cloud/settings/api-keys round trip.

    Models the queries each request makes against the SAME mock session
    (httpx + ASGITransport runs them sequentially):

      Request 1 (POST /cloud/login):
        1. SELECT User by email           -> user
        2. SELECT Tenant by owner_id      -> tenant

      Request 2 (POST /cloud/settings/api-keys):
        3. _get_optional_user JOIN query  -> (user, tenant)  via .one_or_none()
        4. SELECT ApiKey list (post-insert refresh) -> [created_key]

    The handler also calls db.add(), db.commit(), db.refresh() — all
    mocked as no-ops. After db.refresh() we make the new ApiKey instance
    look "real enough" for template rendering: id, key_id, name,
    created_at, last_used_at.
    """
    from datetime import UTC, datetime

    user, tenant = _build_user_and_tenant(user_data)
    if user is not None:
        user._paired_tenant = tenant

    # Container so the mock can hand back the post-insert row in query #4.
    created: dict[str, object] = {}

    def _make_keys_listing_result():
        result = MagicMock()
        result.scalars = MagicMock(
            return_value=MagicMock(
                all=MagicMock(return_value=[created["api_key"]] if "api_key" in created else []),
            )
        )
        return result

    db = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _make_scalar(user),  # request 1, query 1: login user lookup
            _make_scalar(tenant),  # request 1, query 2: tenant lookup
            _make_scalar(user),  # request 2, query 1: session user lookup
            _make_scalar(tenant),  # request 2, query 2: session tenant lookup
            _make_keys_listing_result(),  # request 2, query 3: ApiKey list (lazy)
            _make_scalar(None),  # safety pad
        ]
    )

    def _add(obj):
        # Capture the ApiKey the handler creates so the listing query can
        # return it. Hydrate the attributes the partial template reads.
        obj.id = "test-key-uuid-0001"
        obj.created_at = datetime.now(UTC)
        obj.last_used_at = None
        created["api_key"] = obj

    db.add = MagicMock(side_effect=_add)
    db.commit = AsyncMock()

    async def _refresh(obj):
        # No-op: _add already populated the attributes the template needs.
        return None

    db.refresh = AsyncMock(side_effect=_refresh)

    async def _get_db():
        yield db

    _get_db.mock_session = db  # type: ignore[attr-defined]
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
    os.environ["REGISTRATION_ENABLED"] = "true"
    get_settings.cache_clear()
    resp = await dashboard_client.get("/cloud/register")
    assert resp.status_code == 200, resp.text
    assert "text/html" in resp.headers["content-type"]


@pytest.mark.asyncio
async def test_get_register_redirects_when_closed(
    app: FastAPI,
    dashboard_client: AsyncClient,
    seeded_user_data: dict,
) -> None:
    """GET /cloud/register redirects to /cloud/login once an account exists and the setting is off."""
    os.environ["REGISTRATION_ENABLED"] = "false"
    get_settings.cache_clear()
    app.dependency_overrides[get_db] = _mock_db_with_user(seeded_user_data)
    try:
        resp = await dashboard_client.get("/cloud/register", follow_redirects=False)
    finally:
        app.dependency_overrides.pop(get_db, None)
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/cloud/billing"),
        ("POST", "/api/v1/billing/checkout"),
        ("POST", "/api/v1/billing/portal"),
        ("GET", "/api/v1/billing/subscription"),
        ("POST", "/api/v1/billing/webhook"),
    ],
)
async def test_billing_routes_are_gone(dashboard_client: AsyncClient, method: str, path: str) -> None:
    """Billing was removed; its former routes fall through to ordinary 404s."""
    resp = await dashboard_client.request(method, path, follow_redirects=False)
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_get_sync_redirects_when_unauthenticated(
    dashboard_client: AsyncClient,
) -> None:
    """GET /cloud/sync without a session bounces to login.

    Smoke test that catches future TemplateResponse / template path regressions
    on the sync page (which was affected by the Starlette 1.0 fix).
    """
    resp = await dashboard_client.get("/cloud/sync", follow_redirects=False)
    assert resp.status_code in (302, 401), resp.text


@pytest.mark.asyncio
async def test_sync_page_shows_entry_aggregates_without_devices(
    app: FastAPI,
    dashboard_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The authenticated sync page renders totals, producers and kinds, and no devices card or table."""
    import valt.server.routers.dashboard as dashboard_mod
    from valt.server.middleware.jwt_auth import CurrentUser
    from valt.server.models import Tenant

    async def signed_in(request, db):
        return CurrentUser(user_id="user-1", tenant_id="tenant-1", email="user@example.test")

    monkeypatch.setattr(dashboard_mod, "_get_optional_user", signed_in)

    tenant = MagicMock(spec=Tenant)
    tenant.schema_name = "t_example"

    async def execute(query, *args, **kwargs):
        sql = str(query)
        result = MagicMock()
        result.scalar_one_or_none.return_value = tenant
        if "GROUP BY producer" in sql:
            result.fetchall.return_value = [("example-producer", 3)]
        elif "GROUP BY kind" in sql:
            result.fetchall.return_value = [("example-kind", 3)]
        elif "MAX(change_seq)" in sql:
            result.scalar.return_value = 42
        else:
            result.scalar.return_value = 3
        return result

    db = MagicMock()
    db.execute = execute

    async def _get_db():
        yield db

    app.dependency_overrides[get_db] = _get_db
    try:
        resp = await dashboard_client.get("/cloud/sync", follow_redirects=False)
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert resp.status_code == 200, resp.text
    assert "example-producer" in resp.text
    assert "example-kind" in resp.text
    assert "42" in resp.text
    assert "Total entries" in resp.text
    assert "device" not in resp.text.replace("width=device-width", "").lower()


def test_test_app_router_parity_with_production() -> None:
    """create_test_app() must include every router create_app() includes.

    Regression guard for the bug class that motivated this branch: the
    dashboard router was missing from the test app, so its 500 errors
    (Starlette 1.0 + Secure cookie) shipped to main with 144 passing
    tests. Whenever a new router is added in production, this assertion
    forces it to also be wired into tests.

    Compares route paths because router objects themselves aren't equal
    across imports.
    """
    from tests.conftest import create_test_app
    from valt.server.main import create_app

    prod_paths = {r.path for r in create_app().routes if hasattr(r, "path")}
    test_paths = {r.path for r in create_test_app().routes if hasattr(r, "path")}

    # Allow test app to have extras (e.g. dev /docs, /openapi.json), but
    # require it to be a SUPERSET of production paths.
    missing = prod_paths - test_paths
    assert not missing, (
        f"create_test_app() is missing {len(missing)} production routes that "
        f"could harbor untested regressions: {sorted(missing)}"
    )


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
            data={"email": seeded_user_data["email"], "password": seeded_user_data["password"]},
            headers={"Origin": "http://testserver"},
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
            data={"email": seeded_user_data["email"], "password": "definitely-not-the-password"},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert resp.status_code == 401, resp.text
        assert "valt_session" not in resp.cookies
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_post_login_rejects_missing_origin(
    app: FastAPI,
    dashboard_client: AsyncClient,
    seeded_user_data: dict,
) -> None:
    """POST /cloud/login without an Origin header is rejected (CSRF).

    The require_same_origin dependency was added in this branch to login
    and register so cross-site form posts cannot create accounts or
    establish sessions. This test pins that behavior.
    """
    app.dependency_overrides[get_db] = _mock_db_with_user(seeded_user_data)
    try:
        resp = await dashboard_client.post(
            "/cloud/login",
            data={"email": seeded_user_data["email"], "password": seeded_user_data["password"]},
            # NO Origin / Referer headers
            follow_redirects=False,
        )
        assert resp.status_code == 403, f"expected 403 Forbidden (CSRF) but got {resp.status_code}: {resp.text[:200]}"
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_post_login_rejects_cross_origin(
    app: FastAPI,
    dashboard_client: AsyncClient,
    seeded_user_data: dict,
) -> None:
    """POST /cloud/login with an attacker-chosen Origin is rejected."""
    app.dependency_overrides[get_db] = _mock_db_with_user(seeded_user_data)
    try:
        resp = await dashboard_client.post(
            "/cloud/login",
            data={"email": seeded_user_data["email"], "password": seeded_user_data["password"]},
            headers={"Origin": "https://evil.example.com"},
            follow_redirects=False,
        )
        assert resp.status_code == 403, f"expected 403 Forbidden (CSRF) but got {resp.status_code}: {resp.text[:200]}"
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
            data={"email": "nobody-exists@example.com", "password": "anything-here-1234"},
            headers={"Origin": "http://testserver"},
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
            data={"email": seeded_user_data["email"], "password": seeded_user_data["password"]},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        set_cookie_header = resp.headers.get("set-cookie", "")
        assert "valt_session" in set_cookie_header
        assert "Secure" not in set_cookie_header, (
            f"cookie marked Secure with SESSION_COOKIE_SECURE=false; raw header: {set_cookie_header!r}"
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
            data={"email": seeded_user_data["email"], "password": seeded_user_data["password"]},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        set_cookie_header = resp.headers.get("set-cookie", "")
        assert "Secure" in set_cookie_header
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# Round-trip: prove the cookie ACTUALLY authorizes the next request
#
# This is the regression test that would have caught the user-visible
# bug directly. It is parameterized over SESSION_COOKIE_SECURE and uses
# httpx's cookie jar to simulate browser behavior:
#
# - secure=false (HTTP self-hosted): cookie has no Secure attribute,
#   the AsyncClient sends it back, /cloud/settings returns 200.
# - secure=true (hosted/HTTPS): cookie has Secure attribute. httpx's
#   cookie jar will not send Secure cookies over the test's plain
#   http://testserver origin, so /cloud/settings receives no cookie
#   and bounces (302 → /cloud/login). This is the EXACT failure mode
#   real browsers hit on plain-HTTP deployments.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("secure_value", "expected_settings_status"),
    [
        ("false", 200),  # cookie sent → settings authorizes → 200
        ("true", 302),  # cookie withheld over HTTP → bounce to /cloud/login
    ],
)
async def test_login_then_settings_round_trip_respects_cookie_secure(
    app: FastAPI,
    dashboard_client: AsyncClient,
    seeded_user_data: dict,
    secure_value: str,
    expected_settings_status: int,
) -> None:
    """End-to-end: POST /cloud/login → cookie set → GET /cloud/settings.

    Header-only assertions (above) prove the Secure attribute is set
    correctly. This test goes one step further and proves the BROWSER
    BEHAVIOR — that the AsyncClient cookie jar mirrors what a real
    browser does over plain HTTP. With secure=true on plain HTTP the
    cookie is silently dropped, so /cloud/settings has no session and
    must bounce to /cloud/login (302).
    """
    os.environ["SESSION_COOKIE_SECURE"] = secure_value
    get_settings.cache_clear()
    app.dependency_overrides[get_db] = _mock_db_for_login_then_settings(seeded_user_data)
    try:
        login_resp = await dashboard_client.post(
            "/cloud/login",
            data={"email": seeded_user_data["email"], "password": seeded_user_data["password"]},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert login_resp.status_code == 302, login_resp.text
        # Login succeeded server-side regardless of Secure setting; cookie
        # delivery to the next request is what differs.

        settings_resp = await dashboard_client.get("/cloud/settings", follow_redirects=False)
        assert settings_resp.status_code == expected_settings_status, (
            f"GET /cloud/settings returned {settings_resp.status_code} for "
            f"SESSION_COOKIE_SECURE={secure_value}; expected "
            f"{expected_settings_status}. Body: {settings_resp.text[:200]}"
        )
        if expected_settings_status == 200:
            assert 'href="/cloud/sync"' in settings_resp.text
            assert "/cloud/billing" not in settings_resp.text
            assert "Billing" not in settings_resp.text
        if expected_settings_status == 302:
            # The bounce target is /cloud/login (the silent-failure UX
            # users actually saw before the fix landed).
            assert settings_resp.headers["location"] == "/cloud/login"
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# POST /cloud/settings/api-keys — create-key flow regression
#
# Background: the create-key form on /cloud/settings is
# wired with htmx (`hx-post="/cloud/settings/api-keys"`). When htmx fails
# to load (the SRI bug) the browser falls back to a native form GET, the
# POST endpoint is never hit, and no key is created — but every existing
# test still passed because nothing actually POSTed to this endpoint.
#
# These tests pin the server side of that flow:
#   - happy path returns 200 + the new key embedded in the partial
#   - missing Origin is rejected (CSRF)
#   - unauthenticated request returns 401
#
# Combined with the SRI tests in test_template_sri.py (which catch the
# client-side breakage), the two layers together would have prevented
# the SRI bug from shipping.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_api_key_returns_partial_with_new_key(
    app: FastAPI,
    dashboard_client: AsyncClient,
    seeded_user_data: dict,
) -> None:
    """Authenticated POST /cloud/settings/api-keys returns 200 + the new key.

    Exercises the full htmx round trip on the server: login establishes
    the session cookie, the cookie is sent to /cloud/settings/api-keys,
    the handler creates the key, persists it, and returns the partial
    HTML with the new key embedded for the user to copy. This is the
    test that would have caught the SRI bug end-to-end if it had existed —
    the bug only manifested in the browser, but a server-side test
    that POSTs to the endpoint at least proves the endpoint itself is
    reachable and functional.
    """
    os.environ["SESSION_COOKIE_SECURE"] = "false"
    get_settings.cache_clear()
    get_db_override = _mock_db_for_login_then_create_api_key(seeded_user_data)
    app.dependency_overrides[get_db] = get_db_override
    try:
        login_resp = await dashboard_client.post(
            "/cloud/login",
            data={"email": seeded_user_data["email"], "password": seeded_user_data["password"]},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert login_resp.status_code == 302, login_resp.text

        create_resp = await dashboard_client.post(
            "/cloud/settings/api-keys",
            data={"name": "example key"},
            headers={"Origin": "http://testserver"},
        )
        assert create_resp.status_code == 200, create_resp.text
        assert "text/html" in create_resp.headers["content-type"]
        body = create_resp.text
        # The partial returns "Key created: <name>" plus the full key
        # value (vlt_<hex>_<hex>) in a readonly input. The vlt_ prefix
        # is the load-bearing assertion: it proves the handler ran the
        # secrets.token_hex + ApiKey insert path, not just that some
        # HTML came back.
        assert "vlt_" in body, (
            f"response did not contain a generated vlt_ key — handler may not have executed. Body: {body[:300]}"
        )
        assert "example key" in body, f"response did not echo the submitted key name. Body: {body[:300]}"

        # Persistence assertions: the handler must actually add, commit,
        # and refresh the new ApiKey. Without these, a regression that
        # rendered the partial without persisting could still pass the
        # response-body checks above.
        mock_session = cast(Any, get_db_override).mock_session
        mock_session.add.assert_called_once()
        mock_session.commit.assert_awaited_once()
        mock_session.refresh.assert_awaited_once()
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_create_api_key_rejects_missing_origin(
    app: FastAPI,
    dashboard_client: AsyncClient,
    seeded_user_data: dict,
) -> None:
    """POST /cloud/settings/api-keys without Origin is rejected (CSRF).

    Pins require_same_origin on the create-key endpoint so a future
    refactor cannot silently drop CSRF protection on key creation.
    """
    os.environ["SESSION_COOKIE_SECURE"] = "false"
    get_settings.cache_clear()
    app.dependency_overrides[get_db] = _mock_db_for_login_then_create_api_key(seeded_user_data)
    try:
        login_resp = await dashboard_client.post(
            "/cloud/login",
            data={"email": seeded_user_data["email"], "password": seeded_user_data["password"]},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert login_resp.status_code == 302

        create_resp = await dashboard_client.post(
            "/cloud/settings/api-keys",
            data={"name": "no-origin"},
            # NO Origin / Referer headers
        )
        assert create_resp.status_code == 403, (
            f"expected 403 (CSRF) but got {create_resp.status_code}: {create_resp.text[:200]}"
        )
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_create_api_key_unauthenticated_returns_401(
    app: FastAPI,
    dashboard_client: AsyncClient,
) -> None:
    """POST /cloud/settings/api-keys without a session cookie returns 401.

    No login first → no valt_session cookie → _get_optional_user returns
    None → handler returns 401 with a short HTML body. Pins that the
    create-key endpoint cannot be invoked anonymously.
    """
    app.dependency_overrides[get_db] = _mock_db_with_user(None)
    try:
        resp = await dashboard_client.post(
            "/cloud/settings/api-keys",
            data={"name": "anon"},
            headers={"Origin": "http://testserver"},
        )
        assert resp.status_code == 401, resp.text
    finally:
        app.dependency_overrides.pop(get_db, None)
