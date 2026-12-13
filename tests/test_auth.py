"""Tests for auth endpoints and JWT utilities."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from jose import jwt
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.config import get_settings
from valt.server.database import get_api_key_session_factory
from valt.server.middleware.auth import _parse_api_key
from valt.server.middleware.jwt_auth import create_access_token, decode_access_token

# ---------------------------------------------------------------------------
# Register endpoint - input validation (no DB needed)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_rejects_invalid_email(client: AsyncClient) -> None:
    """POST /api/v1/auth/register rejects a non-email string."""
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "not-an-email", "password": "validpassword123"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_register_rejects_short_password(client: AsyncClient) -> None:
    """POST /api/v1/auth/register rejects passwords shorter than 8 characters."""
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "user@example.com", "password": "short"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_register_rejects_missing_email(client: AsyncClient) -> None:
    """POST /api/v1/auth/register rejects requests missing the email field."""
    response = await client.post(
        "/api/v1/auth/register",
        json={"password": "validpassword123"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_register_rejects_missing_password(client: AsyncClient) -> None:
    """POST /api/v1/auth/register rejects requests missing the password field."""
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "user@example.com"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_register_when_disabled_returns_403(client: AsyncClient) -> None:
    """POST /api/v1/auth/register returns 403 when registration is disabled."""
    # Reset the cache so our env override sticks
    get_settings.cache_clear()

    import os

    original = os.environ.get("ENABLE_REGISTRATION")
    os.environ["ENABLE_REGISTRATION"] = "false"
    get_settings.cache_clear()

    try:
        response = await client.post(
            "/api/v1/auth/register",
            json={"email": "user@example.com", "password": "validpassword123"},
        )
        assert response.status_code == 403
        assert "disabled" in response.json()["detail"].lower()
    finally:
        if original is None:
            del os.environ["ENABLE_REGISTRATION"]
        else:
            os.environ["ENABLE_REGISTRATION"] = original
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Login endpoint - returns 401 for bad credentials (mocked DB)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_returns_401_for_unknown_user() -> None:
    """POST /api/v1/auth/login returns 401 when the user does not exist."""
    from httpx import ASGITransport
    from httpx import AsyncClient as TestClient

    from tests.conftest import create_test_app
    from valt.server.database import get_db

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None

    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_result

    async def override_get_db():
        yield mock_session

    test_app = create_test_app()
    test_app.dependency_overrides[get_db] = override_get_db

    async with TestClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as ac:
        response = await ac.post(
            "/api/v1/auth/login",
            json={"email": "nobody@example.com", "password": "somepassword"},
        )

    assert response.status_code == 401
    assert "Invalid" in response.json()["detail"]


# ---------------------------------------------------------------------------
# API key format parsing (pure unit tests, no HTTP)
# ---------------------------------------------------------------------------


def test_parse_api_key_valid_format() -> None:
    """_parse_api_key correctly parses a well-formed vlt_ key."""
    key_id, secret = _parse_api_key("Bearer vlt_abc123def456_xyz789uvw012mno345")
    assert key_id == "abc123def456"
    assert secret == "xyz789uvw012mno345"


def test_parse_api_key_rejects_missing_bearer_prefix() -> None:
    """_parse_api_key raises ValueError when 'Bearer ' prefix is absent."""
    with pytest.raises(ValueError, match="Bearer"):
        _parse_api_key("vlt_abc123_xyz789")


def test_parse_api_key_rejects_wrong_prefix() -> None:
    """_parse_api_key raises ValueError for a token that lacks the vlt_ prefix."""
    with pytest.raises(ValueError, match="Invalid API key format"):
        _parse_api_key("Bearer tok_abc123_xyz789")


def test_parse_api_key_rejects_too_few_parts() -> None:
    """_parse_api_key raises ValueError when the key has fewer than 3 underscore segments."""
    with pytest.raises(ValueError, match="Invalid API key format"):
        _parse_api_key("Bearer vlt_onlytwoparts")


def test_parse_api_key_rejects_too_many_parts() -> None:
    """_parse_api_key raises ValueError when extra underscores produce too many segments."""
    with pytest.raises(ValueError, match="Invalid API key format"):
        _parse_api_key("Bearer vlt_part1_part2_extrapart")


def test_parse_api_key_rejects_empty_string() -> None:
    """_parse_api_key raises ValueError for an empty authorization string."""
    with pytest.raises(ValueError):
        _parse_api_key("")


# ---------------------------------------------------------------------------
# API key HTTP auth - malformed keys return 401
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_key_auth_rejects_missing_header(client: AsyncClient) -> None:
    """Sync endpoints return 401 when no Authorization header is provided."""
    response = await client.get("/api/v1/sync/pull")
    assert response.status_code == 401
    assert "Missing Authorization header" in response.json()["detail"]


@pytest.mark.asyncio
async def test_api_key_auth_rejects_malformed_key(client: AsyncClient) -> None:
    """Sync endpoints return 401 for a malformed API key."""
    response = await client.get(
        "/api/v1/sync/pull",
        headers={"Authorization": "Bearer malformed-key-no-prefix"},
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_api_key_auth_rejects_key_without_vlt_prefix(client: AsyncClient) -> None:
    """Sync endpoints return 401 for an API key missing the vlt_ prefix."""
    response = await client.get(
        "/api/v1/sync/pull",
        headers={"Authorization": "Bearer sk_abc123_xyz789abc"},
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_api_key_auth_rejects_bearer_without_token(client: AsyncClient) -> None:
    """Sync endpoints return 401 when Authorization is just 'Bearer ' with nothing after."""
    response = await client.get(
        "/api/v1/sync/pull",
        headers={"Authorization": "Bearer "},
    )
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# JWT token creation and decoding (pure unit tests, no HTTP)
# ---------------------------------------------------------------------------


def test_create_access_token_returns_string() -> None:
    """create_access_token returns a non-empty string."""
    get_settings.cache_clear()
    token = create_access_token(user_id="user-123", tenant_id="tenant-456")
    assert isinstance(token, str)
    assert len(token) > 0


def test_create_and_decode_access_token_roundtrip() -> None:
    """A token created by create_access_token can be decoded by decode_access_token."""
    get_settings.cache_clear()
    token = create_access_token(user_id="user-abc", tenant_id="tenant-xyz")
    payload = decode_access_token(token)
    assert payload["sub"] == "user-abc"
    assert payload["tenant_id"] == "tenant-xyz"


def test_decoded_token_has_expiry() -> None:
    """A decoded access token contains an 'exp' claim."""
    get_settings.cache_clear()
    token = create_access_token(user_id="user-1", tenant_id="tenant-1")
    payload = decode_access_token(token)
    assert "exp" in payload


def test_decode_token_rejects_tampered_signature() -> None:
    """decode_access_token raises JWTError when the token signature is invalid."""
    from jose import JWTError

    get_settings.cache_clear()
    token = create_access_token(user_id="user-1", tenant_id="tenant-1")

    # Tamper with the last few characters of the signature
    tampered = token[:-4] + "XXXX"

    with pytest.raises(JWTError):
        decode_access_token(tampered)


def test_decode_token_signed_with_wrong_key_raises() -> None:
    """decode_access_token raises JWTError for a token signed with a different secret."""
    from jose import JWTError

    settings = get_settings()
    payload = {"sub": "user-1", "tenant_id": "tenant-1"}
    token = jwt.encode(payload, "wrong-secret", algorithm=settings.JWT_ALGORITHM)

    with pytest.raises(JWTError):
        decode_access_token(token)


# ---------------------------------------------------------------------------
# JWT tenant ownership verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_jwt_auth_rejects_tenant_not_owned_by_user() -> None:
    """get_current_user returns 403 when the tenant's owner_id doesn't match the JWT user."""
    from httpx import ASGITransport
    from httpx import AsyncClient as TestClient

    from tests.conftest import create_test_app
    from valt.server.database import get_db

    # Create test app first so settings are configured
    test_app = create_test_app()

    # Now create token with the test settings
    token = create_access_token(user_id="user-1", tenant_id="tenant-1")

    # Mock user lookup (user exists, active)
    mock_user = MagicMock()
    mock_user.id = "user-1"
    mock_user.email = "user1@example.com"
    mock_user.is_active = True

    # Mock tenant lookup (tenant exists but owned by different user)
    mock_tenant = MagicMock()
    mock_tenant.id = "tenant-1"
    mock_tenant.owner_id = "user-OTHER"  # Different owner!
    mock_tenant.is_active = True

    call_count = 0

    mock_session = AsyncMock()

    async def mock_execute(*args, **kwargs):
        nonlocal call_count
        result = MagicMock()
        if call_count == 0:
            # First call: select(User)
            result.scalar_one_or_none.return_value = mock_user
        else:
            # Second call: select(Tenant)
            result.scalar_one_or_none.return_value = mock_tenant
        call_count += 1
        return result

    mock_session.execute = mock_execute

    async def override_get_db():
        nonlocal call_count
        call_count = 0
        yield mock_session

    test_app.dependency_overrides[get_db] = override_get_db

    # Hit an endpoint that uses get_current_user (api-keys list)
    async with TestClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as ac:
        ac.cookies.set("valt_session", token)
        response = await ac.get("/api/v1/auth/api-keys")

    assert response.status_code == 403
    assert "Not authorized" in response.json()["detail"]


@pytest.mark.asyncio
async def test_api_key_auth_requires_active_tenant(app: FastAPI, client: AsyncClient) -> None:
    session = AsyncMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    session.execute.return_value = Mock(scalar_one_or_none=Mock(return_value=None))
    app.dependency_overrides[get_api_key_session_factory] = lambda: Mock(return_value=session)

    response = await client.get("/api/v1/sync/status", headers={"Authorization": "Bearer vlt_example_secret"})

    assert response.status_code == 401
    sql = str(session.execute.await_args.args[0])
    assert "tenants.id = api_keys.tenant_id AND tenants.is_active IS true" in sql
    session.commit.assert_not_awaited()
