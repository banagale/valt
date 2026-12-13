"""Tests for auth endpoints and JWT utilities."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, Mock

import jwt
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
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
    token = create_access_token(user_id="user-123", tenant_id="tenant-456", token_version=0)
    assert isinstance(token, str)
    assert len(token) > 0


def test_create_and_decode_access_token_roundtrip() -> None:
    """A token created by create_access_token can be decoded by decode_access_token."""
    get_settings.cache_clear()
    token = create_access_token(user_id="user-abc", tenant_id="tenant-xyz", token_version=3)
    payload = decode_access_token(token)
    assert payload["sub"] == "user-abc"
    assert payload["tenant_id"] == "tenant-xyz"
    assert payload["token_version"] == 3


def test_access_token_header_is_hs256() -> None:
    """Sessions are signed with HS256, whatever the environment says."""
    token = create_access_token(user_id="user-1", tenant_id="tenant-1", token_version=0)
    assert jwt.get_unverified_header(token)["alg"] == "HS256"


def test_decoded_token_has_expiry() -> None:
    """A decoded access token contains an 'exp' claim."""
    get_settings.cache_clear()
    token = create_access_token(user_id="user-1", tenant_id="tenant-1", token_version=0)
    payload = decode_access_token(token)
    assert "exp" in payload


def _claims(**overrides: object) -> dict:
    claims: dict = {
        "sub": "user-1",
        "tenant_id": "tenant-1",
        "token_version": 0,
        "exp": datetime.now(UTC) + timedelta(hours=1),
    }
    claims.update(overrides)
    return {k: v for k, v in claims.items() if v is not None}


def test_decode_token_rejects_tampered_signature() -> None:
    """decode_access_token raises InvalidTokenError when the token signature is invalid."""
    get_settings.cache_clear()
    token = create_access_token(user_id="user-1", tenant_id="tenant-1", token_version=0)

    # Tamper with the last few characters of the signature
    tampered = token[:-4] + "XXXX"

    with pytest.raises(jwt.InvalidTokenError):
        decode_access_token(tampered)


def test_decode_token_signed_with_wrong_key_raises() -> None:
    """decode_access_token raises InvalidTokenError for a token signed with a different secret."""
    token = jwt.encode(_claims(), "wrong-secret-of-adequate-length-0123456789", algorithm="HS256")

    with pytest.raises(jwt.InvalidTokenError):
        decode_access_token(token)


@pytest.mark.parametrize("algorithm", ["HS384"])
def test_decode_token_rejects_other_algorithms(algorithm: str) -> None:
    """A token signed with the right key but another algorithm is refused."""
    token = jwt.encode(_claims(), get_settings().API_SECRET_KEY, algorithm=algorithm)

    with pytest.raises(jwt.InvalidTokenError):
        decode_access_token(token)


def test_decode_token_rejects_unsigned_token() -> None:
    """An alg=none token is refused."""
    token = jwt.encode(_claims(), None, algorithm="none")

    with pytest.raises(jwt.InvalidTokenError):
        decode_access_token(token)


def test_decode_token_rejects_expired_token() -> None:
    token = jwt.encode(
        _claims(exp=datetime.now(UTC) - timedelta(seconds=5)),
        get_settings().API_SECRET_KEY,
        algorithm="HS256",
    )

    with pytest.raises(jwt.ExpiredSignatureError):
        decode_access_token(token)


@pytest.mark.parametrize("claim", ["sub", "tenant_id", "exp", "token_version"])
def test_decode_token_rejects_missing_claim(claim: str) -> None:
    """Every session claim is required; tokens issued before token_version existed are refused."""
    claims = _claims()
    del claims[claim]
    token = jwt.encode(claims, get_settings().API_SECRET_KEY, algorithm="HS256")

    with pytest.raises(jwt.MissingRequiredClaimError):
        decode_access_token(token)


# ---------------------------------------------------------------------------
# API key creation (JSON)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_api_key_json_is_not_cacheable() -> None:
    """POST /api/v1/auth/api-keys returns the full key once, marked no-store."""
    from datetime import UTC, datetime

    from httpx import ASGITransport

    from tests.conftest import create_test_app
    from valt.server.database import get_db
    from valt.server.main import build_asgi_app
    from valt.server.middleware.jwt_auth import CurrentUser, get_current_user

    test_app = create_test_app()
    mock_session = MagicMock()
    mock_session.commit = AsyncMock()

    def _add(obj):
        obj.id = "00000000-0000-4000-8000-000000000001"
        obj.created_at = datetime.now(UTC)
        obj.last_used_at = None

    mock_session.add = MagicMock(side_effect=_add)
    mock_session.refresh = AsyncMock()

    async def override_get_db():
        yield mock_session

    test_app.dependency_overrides[get_db] = override_get_db
    test_app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user_id="user-1", tenant_id="tenant-1", email="user@example.test"
    )

    async with AsyncClient(transport=ASGITransport(app=build_asgi_app(test_app)), base_url="http://testserver") as ac:
        response = await ac.post(
            "/api/v1/auth/api-keys",
            json={"name": "example key"},
            headers={"Origin": "http://testserver"},
        )

    assert response.status_code == 201, response.text
    assert response.json()["full_key"].startswith("vlt_")
    assert response.headers["cache-control"] == "no-store"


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
    token = create_access_token(user_id="user-1", tenant_id="tenant-1", token_version=0)

    # Mock user lookup (user exists, active)
    mock_user = MagicMock()
    mock_user.id = "user-1"
    mock_user.email = "user1@example.com"
    mock_user.is_active = True
    mock_user.token_version = 0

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


# ---------------------------------------------------------------------------
# Session revocation on password change
# ---------------------------------------------------------------------------

OLD_PASSWORD = "correct-horse-battery"


class _AccountDb:
    """Fake session holding one user and one tenant; applies UPDATEs to the user."""

    def __init__(self) -> None:
        import bcrypt
        from sqlalchemy.sql.dml import Update

        from valt.server.models import Tenant, User

        self._update_type = Update
        self.user = MagicMock(spec=User)
        self.user.id = "user-1"
        self.user.email = "user@example.test"
        self.user.is_active = True
        self.user.is_verified = False
        self.user.created_at = datetime(2026, 1, 1, tzinfo=UTC)
        self.user.token_version = 0
        self.user.hashed_password = bcrypt.hashpw(OLD_PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()
        self.tenant = MagicMock(spec=Tenant)
        self.tenant.id = "tenant-1"
        self.tenant.owner_id = "user-1"
        self.tenant.is_active = True
        self.tenant.name = "Example"
        self.tenant.slug = "example"
        self.updates: list[str] = []

    async def execute(self, query, *args, **kwargs):
        from sqlalchemy.dialects import postgresql

        compiled = query.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        result = MagicMock()
        if isinstance(query, self._update_type):
            self.updates.append(sql)
            if "token_version=(users.token_version +" in sql:
                self.user.token_version += 1
            if "hashed_password" in compiled.params:
                self.user.hashed_password = compiled.params["hashed_password"]
            if "email" in compiled.params:
                self.user.email = compiled.params["email"]
            return result
        if "FROM tenants" in sql:
            result.scalar_one_or_none.return_value = self.tenant
        elif "users.email =" in sql:
            result.scalar_one_or_none.return_value = None
        else:
            result.scalar_one_or_none.return_value = self.user
        return result

    async def commit(self) -> None:
        pass

    async def refresh(self, obj) -> None:
        pass


def _account_client(fake: _AccountDb):
    from httpx import ASGITransport
    from httpx import AsyncClient as TestClient

    from tests.conftest import create_test_app
    from valt.server.database import get_db

    test_app = create_test_app()

    async def override_get_db():
        yield fake

    test_app.dependency_overrides[get_db] = override_get_db
    return TestClient(transport=ASGITransport(app=test_app), base_url="http://testserver")


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Origin": "http://testserver"}


@pytest.mark.asyncio
async def test_password_change_revokes_existing_sessions() -> None:
    """A token issued before a password change is refused after it, the caller's included."""
    fake = _AccountDb()
    async with _account_client(fake) as ac:
        old_token = create_access_token(user_id="user-1", tenant_id="tenant-1", token_version=0)
        assert (await ac.get("/api/v1/account", headers=_bearer(old_token))).status_code == 200

        resp = await ac.patch(
            "/api/v1/account",
            json={"password": "a-new-password-123", "current_password": OLD_PASSWORD},
            headers=_bearer(old_token),
        )
        assert resp.status_code == 200, resp.text
        assert "access_token" not in resp.json()
        assert fake.user.token_version == 1
        # Hash and version change in one statement.
        assert len(fake.updates) == 1

        refused = await ac.get("/api/v1/account", headers=_bearer(old_token))
        assert refused.status_code == 401

        new_token = create_access_token(user_id="user-1", tenant_id="tenant-1", token_version=1)
        assert (await ac.get("/api/v1/account", headers=_bearer(new_token))).status_code == 200


@pytest.mark.asyncio
async def test_email_only_change_keeps_session() -> None:
    fake = _AccountDb()
    async with _account_client(fake) as ac:
        token = create_access_token(user_id="user-1", tenant_id="tenant-1", token_version=0)
        resp = await ac.patch(
            "/api/v1/account",
            json={"email": "other@example.com", "current_password": OLD_PASSWORD},
            headers=_bearer(token),
        )
        assert resp.status_code == 200, resp.text
        assert fake.user.token_version == 0
        assert all("token_version" not in sql for sql in fake.updates)
        assert (await ac.get("/api/v1/account", headers=_bearer(token))).status_code == 200


@pytest.mark.asyncio
async def test_stale_token_version_refused_on_dashboard() -> None:
    """The dashboard uses the same resolver, so a revoked session bounces to login."""
    fake = _AccountDb()
    fake.user.token_version = 2
    async with _account_client(fake) as ac:
        ac.cookies.set("valt_session", create_access_token(user_id="user-1", tenant_id="tenant-1", token_version=1))
        resp = await ac.get("/cloud/settings", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/cloud/login"


# ---------------------------------------------------------------------------
# Same-origin check depends on the credential
# ---------------------------------------------------------------------------

KEY_UUID = "00000000-0000-4000-8000-000000000001"


class _MutationDb(_AccountDb):
    """_AccountDb that also serves API-key rows and accepts inserts."""

    def __init__(self) -> None:
        super().__init__()
        self.added: list[object] = []
        self.commits = 0

    async def execute(self, query, *args, **kwargs):
        if "FROM api_keys" in str(query):
            key = MagicMock()
            key.key_id = "0123456789abcdef"
            result = MagicMock()
            result.scalar_one_or_none.return_value = key
            return result
        return await super().execute(query, *args, **kwargs)

    def add(self, obj) -> None:
        obj.id = KEY_UUID
        obj.created_at = datetime(2026, 1, 1, tzinfo=UTC)
        obj.last_used_at = None
        self.added.append(obj)

    def add_all(self, objs) -> None:
        self.added.extend(objs)

    async def commit(self) -> None:
        self.commits += 1


MUTATIONS = [
    ("POST", "/api/v1/auth/api-keys", {"name": "example key"}, 201),
    ("DELETE", f"/api/v1/auth/api-keys/{KEY_UUID}", None, 204),
    ("PATCH", "/api/v1/account", {"email": "other@example.com", "current_password": OLD_PASSWORD}, 200),
    ("DELETE", "/api/v1/account", None, 200),
]


def _session_token() -> str:
    return create_access_token(user_id="user-1", tenant_id="tenant-1", token_version=0)


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body", "expected"), MUTATIONS)
async def test_bearer_jwt_without_origin_reaches_mutations(method: str, path: str, body, expected: int) -> None:
    """A Bearer-JWT client sends no Origin or Referer and is not refused by the CSRF check."""
    fake = _MutationDb()
    async with _account_client(fake) as ac:
        resp = await ac.request(method, path, json=body, headers={"Authorization": f"Bearer {_session_token()}"})
    assert resp.status_code == expected, resp.text
    assert fake.commits >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body", "expected"), MUTATIONS)
@pytest.mark.parametrize(
    "origin_headers",
    [{}, {"Origin": "https://evil.example.com"}, {"Referer": "https://evil.example.com/page"}],
)
async def test_cookie_without_trusted_origin_is_refused(
    method: str, path: str, body, expected: int, origin_headers: dict[str, str]
) -> None:
    fake = _MutationDb()
    async with _account_client(fake) as ac:
        ac.cookies.set("valt_session", _session_token())
        resp = await ac.request(method, path, json=body, headers=origin_headers)
    assert resp.status_code == 403
    assert resp.json()["detail"] == "CSRF validation failed"
    assert fake.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body", "expected"), MUTATIONS)
async def test_cookie_with_trusted_origin_reaches_mutations(method: str, path: str, body, expected: int) -> None:
    fake = _MutationDb()
    async with _account_client(fake) as ac:
        ac.cookies.set("valt_session", _session_token())
        resp = await ac.request(method, path, json=body, headers={"Origin": "http://testserver"})
    assert resp.status_code == expected, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body", "expected"), MUTATIONS)
async def test_invalid_bearer_does_not_exempt_a_cookie(method: str, path: str, body, expected: int) -> None:
    """A bad Bearer token never earns the exemption, even with a valid cookie alongside."""
    fake = _MutationDb()
    async with _account_client(fake) as ac:
        ac.cookies.set("valt_session", _session_token())
        resp = await ac.request(method, path, json=body, headers={"Authorization": "Bearer not-a-valid-jwt"})
    assert resp.status_code == 401
    assert fake.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body", "expected"), MUTATIONS)
async def test_api_key_header_does_not_exempt_a_cookie(method: str, path: str, body, expected: int) -> None:
    """An API-key Authorization header is not a JWT; the cookie session is still origin-checked."""
    fake = _MutationDb()
    async with _account_client(fake) as ac:
        ac.cookies.set("valt_session", _session_token())
        resp = await ac.request(
            method, path, json=body, headers={"Authorization": "Bearer vlt_0123456789abcdef_000000000000000000000000"}
        )
    assert resp.status_code == 403
    assert fake.commits == 0
