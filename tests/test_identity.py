"""Shared identity service: one set of email and password rules for the API and
the dashboard, lowercase email storage and matching, and equal-work login.

The database is a small in-memory fake that understands the handful of
statements the service issues; create_tenant is replaced because it runs
tenant DDL.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import MagicMock

import bcrypt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects import postgresql

from tests.conftest import create_test_app
from valt.server.config import get_settings
from valt.server.database import get_db
from valt.server.models import Tenant, User
from valt.server.services import identity, passwords

ORIGIN = {"Origin": "http://testserver"}
PASSWORD = "correct-horse-battery"


class FakeDb:
    """In-memory users and tenants for the identity service's queries."""

    def __init__(self) -> None:
        self.users: list[User] = []
        self.tenants: list[Tenant] = []
        self.statements: list[str] = []
        self.commits = 0

    def add_user(self, email: str, password: str = PASSWORD, is_active: bool = True) -> User:
        user = User(
            id=f"user-{len(self.users) + 1}",
            email=email,
            hashed_password=bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode(),
            is_active=is_active,
            token_version=0,
        )
        self.users.append(user)
        self.tenants.append(Tenant(id=f"tenant-{len(self.tenants) + 1}", owner_id=user.id, is_active=True))
        return user

    async def execute(self, query, params=None):
        compiled = query.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        self.statements.append(sql)
        result = MagicMock()
        if "pg_advisory_xact_lock" in sql:
            assert params == {"lock_id": identity.REGISTRATION_LOCK_ID}
        elif "FROM users" in sql and "WHERE" not in sql:
            result.scalar_one_or_none.return_value = self.users[0].id if self.users else None
        elif "FROM users" in sql and "users.email =" in sql:
            email = compiled.params["email_1"]
            match = next((u for u in self.users if u.email == email), None)
            value = match.id if match is not None and sql.startswith("SELECT users.id \n") else match
            result.scalar_one_or_none.return_value = value
        elif "FROM tenants" in sql:
            owner = compiled.params["owner_id_1"]
            result.scalar_one_or_none.return_value = next((t for t in self.tenants if t.owner_id == owner), None)
        else:
            result.scalar_one_or_none.return_value = None
        return result

    def add(self, obj) -> None:
        if isinstance(obj, User):
            obj.id = f"user-{len(self.users) + 1}"
            obj.is_active = True
            self.users.append(obj)

    async def flush(self) -> None:
        pass

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj) -> None:
        pass


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> FakeDb:
    db = FakeDb()

    async def fake_create_tenant(session, user_id: str, name: str, slug: str) -> Tenant:
        tenant = Tenant(id=f"tenant-{len(db.tenants) + 1}", owner_id=user_id, name=name, slug=slug, is_active=True)
        db.tenants.append(tenant)
        return tenant

    monkeypatch.setattr(identity, "create_tenant", fake_create_tenant)
    # Fast hashes for registration in tests; verification still runs real bcrypt.
    monkeypatch.setattr(
        passwords, "hash_password", lambda pw: bcrypt.hashpw(pw.encode(), bcrypt.gensalt(rounds=4)).decode()
    )
    return db


@pytest.fixture
def app_with_db(fake_db: FakeDb) -> FastAPI:
    app = create_test_app()

    async def override_get_db():
        yield fake_db

    app.dependency_overrides[get_db] = override_get_db
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


async def _api_register(ac: AsyncClient, email: str, password: str = PASSWORD):
    return await ac.post("/api/v1/auth/register", json={"email": email, "password": password})


async def _dashboard_register(ac: AsyncClient, email: str, password: str = PASSWORD):
    return await ac.post(
        "/cloud/register",
        data={"email": email, "password": password, "confirm_password": password},
        headers=ORIGIN,
        follow_redirects=False,
    )


# ---------------------------------------------------------------------------
# canonical_email
# ---------------------------------------------------------------------------


def test_canonical_email_lowercases_whole_address() -> None:
    assert identity.canonical_email("Alice.Example@Example.COM") == "alice.example@example.com"


@pytest.mark.parametrize("value", ["not-an-email", "", "user@", "@example.com", "a b@example.com"])
def test_canonical_email_rejects_invalid(value: str) -> None:
    with pytest.raises(ValueError):
        identity.canonical_email(value)


# ---------------------------------------------------------------------------
# One set of rules on both surfaces
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("email", ["not-an-email", "user@", "a b@example.com"])
async def test_both_surfaces_reject_the_same_invalid_email(app_with_db: FastAPI, fake_db: FakeDb, email: str) -> None:
    async with _client(app_with_db) as ac:
        api = await _api_register(ac, email)
        dash = await _dashboard_register(ac, email)
    assert api.status_code == 422
    assert dash.status_code == 400
    assert "valid email" in dash.text
    assert fake_db.users == []


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["short", "x" * 73, "€" * 25])
async def test_both_surfaces_reject_the_same_invalid_password(
    app_with_db: FastAPI, fake_db: FakeDb, password: str
) -> None:
    async with _client(app_with_db) as ac:
        api = await _api_register(ac, "new@example.com", password)
        dash = await _dashboard_register(ac, "new@example.com", password)
    assert api.status_code == 422
    assert dash.status_code == 400
    assert fake_db.users == []


@pytest.mark.asyncio
async def test_register_rejects_invalid_password_directly(fake_db: FakeDb) -> None:
    """The service enforces the password rules itself, not only the API schema."""
    with pytest.raises(identity.InvalidRegistration, match="at least 8"):
        await identity.register_user(fake_db, "new@example.com", "short")


# ---------------------------------------------------------------------------
# Lowercase storage and matching
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_mixed_case_register_then_login(app_with_db: FastAPI, fake_db: FakeDb) -> None:
    async with _client(app_with_db) as ac:
        reg = await _api_register(ac, "New.User@Example.COM")
        assert reg.status_code == 201, reg.text
        assert fake_db.users[0].email == "new.user@example.com"
        login = await ac.post("/api/v1/auth/login", json={"email": "NEW.user@example.com", "password": PASSWORD})
    assert login.status_code == 200, login.text


@pytest.mark.asyncio
async def test_dashboard_mixed_case_register_then_login(app_with_db: FastAPI, fake_db: FakeDb) -> None:
    async with _client(app_with_db) as ac:
        reg = await _dashboard_register(ac, "New.User@Example.COM")
        assert reg.status_code == 302, reg.text
        assert fake_db.users[0].email == "new.user@example.com"
        login = await ac.post(
            "/cloud/login",
            data={"email": "new.USER@example.com", "password": PASSWORD},
            headers=ORIGIN,
            follow_redirects=False,
        )
    assert login.status_code == 302, login.text


@pytest.mark.asyncio
async def test_case_only_duplicate_refused_on_both_surfaces(app_with_db: FastAPI, fake_db: FakeDb) -> None:
    fake_db.add_user("existing@example.com")
    async with _client(app_with_db) as ac:
        api = await _api_register(ac, "Existing@Example.com")
        dash = await _dashboard_register(ac, "EXISTING@example.com")
    assert api.status_code == 409
    assert dash.status_code == 400
    assert "already registered" in dash.text
    assert len(fake_db.users) == 1


@pytest.mark.asyncio
async def test_account_email_change_is_lowercased(fake_db: FakeDb) -> None:
    from valt.server.middleware.jwt_auth import CurrentUser, get_current_user

    user = fake_db.add_user("existing@example.com")
    user.is_verified = False
    user.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    fake_db.add_user("taken@example.com")
    fake_db.tenants[0].name = "Example"
    fake_db.tenants[0].slug = "example"

    updates: list[dict] = []
    original_execute = fake_db.execute

    async def execute(query, params=None):
        if query.__visit_name__ == "update":
            compiled = query.compile(dialect=postgresql.dialect())
            updates.append(dict(compiled.params))
            return MagicMock()
        if query.__visit_name__ == "select" and "FROM tenants" in str(query) and "tenants.id =" in str(query):
            result = MagicMock()
            result.scalar_one_or_none.return_value = fake_db.tenants[0]
            return result
        if "FROM users" in str(query) and "users.id =" in str(query):
            result = MagicMock()
            result.scalar_one_or_none.return_value = user
            return result
        return await original_execute(query, params)

    fake_db.execute = execute

    app = create_test_app()

    async def override_get_db():
        yield fake_db

    async def override_user() -> CurrentUser:
        return CurrentUser(user_id=user.id, tenant_id="tenant-1", email=user.email)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_user
    async with _client(app) as ac:
        taken = await ac.patch(
            "/api/v1/account", json={"email": "Taken@Example.com", "current_password": PASSWORD}, headers=ORIGIN
        )
        changed = await ac.patch(
            "/api/v1/account", json={"email": "Renamed@Example.COM", "current_password": PASSWORD}, headers=ORIGIN
        )
    assert taken.status_code == 409
    assert changed.status_code == 200, changed.text
    assert [u["email"] for u in updates] == ["renamed@example.com"]


# ---------------------------------------------------------------------------
# Equal-work login
# ---------------------------------------------------------------------------


@pytest.fixture
def verify_spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the hash every password verification runs against."""
    seen: list[str] = []
    real = passwords.verify_password

    def spy(password: str, hashed_password: str) -> bool:
        seen.append(hashed_password)
        return real(password, hashed_password)

    monkeypatch.setattr(passwords, "verify_password", spy)
    return seen


@pytest.mark.asyncio
async def test_dummy_hash_uses_production_rounds() -> None:
    assert passwords.DUMMY_PASSWORD_HASH.startswith(f"$2b${passwords.BCRYPT_ROUNDS:02d}$")


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["api", "dashboard"])
@pytest.mark.parametrize("known", [True, False])
async def test_login_verifies_once_for_known_and_unknown_email(
    app_with_db: FastAPI, fake_db: FakeDb, verify_spy: list[str], surface: str, known: bool
) -> None:
    user = fake_db.add_user("known@example.com")
    email = "known@example.com" if known else "unknown@example.com"
    async with _client(app_with_db) as ac:
        if surface == "api":
            resp = await ac.post("/api/v1/auth/login", json={"email": email, "password": "wrong-password"})
        else:
            resp = await ac.post("/cloud/login", data={"email": email, "password": "wrong-password"}, headers=ORIGIN)
    assert resp.status_code == 401
    expected = user.hashed_password if known else passwords.DUMMY_PASSWORD_HASH
    assert verify_spy == [expected]


@pytest.mark.asyncio
async def test_dashboard_login_with_malformed_email_still_verifies(app_with_db: FastAPI, verify_spy: list[str]) -> None:
    async with _client(app_with_db) as ac:
        resp = await ac.post("/cloud/login", data={"email": "not-an-email", "password": PASSWORD}, headers=ORIGIN)
    assert resp.status_code == 401
    assert verify_spy == [passwords.DUMMY_PASSWORD_HASH]


@pytest.mark.asyncio
async def test_authenticate_never_matches_dummy_hash(fake_db: FakeDb) -> None:
    assert await identity.authenticate(fake_db, "unknown@example.com", PASSWORD) is None


@pytest.mark.asyncio
async def test_password_verification_runs_off_the_event_loop(fake_db: FakeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    loop_thread = threading.get_ident()
    threads: list[int] = []

    def record(password: str, hashed_password: str) -> bool:
        threads.append(threading.get_ident())
        return False

    monkeypatch.setattr(passwords, "verify_password", record)
    await identity.authenticate(fake_db, "unknown@example.com", PASSWORD)
    assert threads and threads[0] != loop_thread


# ---------------------------------------------------------------------------
# First-account registration gate
# ---------------------------------------------------------------------------


@pytest.fixture
def registration_setting():
    """Set REGISTRATION_ENABLED for one test (conftest restores it afterwards)."""

    def set_to(value: str) -> None:
        os.environ["REGISTRATION_ENABLED"] = value
        get_settings.cache_clear()

    return set_to


@pytest.mark.asyncio
async def test_api_first_account_allowed_then_closed(
    app_with_db: FastAPI, fake_db: FakeDb, registration_setting
) -> None:
    registration_setting("false")
    async with _client(app_with_db) as ac:
        first = await _api_register(ac, "first@example.com")
        second = await _api_register(ac, "second@example.com")
    assert first.status_code == 201, first.text
    assert second.status_code == 403
    assert "disabled" in second.json()["detail"].lower()
    assert [u.email for u in fake_db.users] == ["first@example.com"]


@pytest.mark.asyncio
async def test_dashboard_first_account_allowed_then_closed(
    app_with_db: FastAPI, fake_db: FakeDb, registration_setting
) -> None:
    registration_setting("false")
    async with _client(app_with_db) as ac:
        first = await _dashboard_register(ac, "first@example.com")
        ac.cookies.clear()
        second = await _dashboard_register(ac, "second@example.com")
    assert first.status_code == 302
    assert first.headers["location"] == "/cloud/settings"
    assert second.status_code == 302
    assert second.headers["location"] == "/cloud/login"
    assert [u.email for u in fake_db.users] == ["first@example.com"]


@pytest.mark.asyncio
async def test_registration_enabled_reopens(app_with_db: FastAPI, fake_db: FakeDb, registration_setting) -> None:
    registration_setting("true")
    fake_db.add_user("existing@example.com")
    async with _client(app_with_db) as ac:
        api = await _api_register(ac, "second@example.com")
        dash = await _dashboard_register(ac, "third@example.com")
    assert api.status_code == 201, api.text
    assert dash.status_code == 302
    assert dash.headers["location"] == "/cloud/settings"
    assert len(fake_db.users) == 3


@pytest.mark.asyncio
async def test_inactive_account_still_closes_registration(fake_db: FakeDb, registration_setting) -> None:
    registration_setting("false")
    fake_db.add_user("deactivated@example.com", is_active=False)
    assert await identity.registration_open(fake_db) is False
    with pytest.raises(identity.RegistrationClosed):
        await identity.register_user(fake_db, "new@example.com", PASSWORD)


@pytest.mark.asyncio
async def test_lock_precedes_existence_check_in_one_transaction(fake_db: FakeDb, registration_setting) -> None:
    """The first-account check runs after the registration lock, inside the creating transaction."""
    registration_setting("false")
    await identity.register_user(fake_db, "first@example.com", PASSWORD)
    assert "pg_advisory_xact_lock" in fake_db.statements[0]
    assert fake_db.statements[1].startswith("SELECT users.id \nFROM users \n LIMIT")
    assert fake_db.commits == 1


@pytest.mark.asyncio
async def test_lock_taken_even_when_registration_enabled(fake_db: FakeDb, registration_setting) -> None:
    """Duplicate-email checks are serialized too."""
    registration_setting("true")
    await identity.register_user(fake_db, "first@example.com", PASSWORD)
    assert "pg_advisory_xact_lock" in fake_db.statements[0]


@pytest.mark.asyncio
async def test_concurrent_first_registrations_one_wins(fake_db: FakeDb, registration_setting) -> None:
    """With the lock modelled as a mutex, two concurrent first sign-ups produce one account."""
    import asyncio

    registration_setting("false")
    lock = asyncio.Lock()
    real_execute = fake_db.execute

    async def execute(query, params=None):
        if "pg_advisory_xact_lock" in str(query):
            await lock.acquire()
            return MagicMock()
        await asyncio.sleep(0)
        return await real_execute(query, params)

    async def commit() -> None:
        fake_db.commits += 1
        lock.release()

    fake_db.execute = execute
    fake_db.commit = commit

    async def attempt(email: str) -> str:
        try:
            await identity.register_user(fake_db, email, PASSWORD)
        except identity.RegistrationClosed:
            lock.release()  # the transaction ends on the error path too
            return "closed"
        return "created"

    outcomes = await asyncio.gather(attempt("one@example.com"), attempt("two@example.com"))
    assert sorted(outcomes) == ["closed", "created"]
    assert len(fake_db.users) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setting", "has_user", "shown"), [("false", False, True), ("false", True, False), ("true", True, True)]
)
async def test_login_page_register_link_follows_availability(
    app_with_db: FastAPI, fake_db: FakeDb, registration_setting, setting: str, has_user: bool, shown: bool
) -> None:
    registration_setting(setting)
    if has_user:
        fake_db.add_user("existing@example.com")
    async with _client(app_with_db) as ac:
        login = await ac.get("/cloud/login")
        register = await ac.get("/cloud/register", follow_redirects=False)
    assert login.status_code == 200
    assert ('href="/cloud/register"' in login.text) is shown
    assert register.status_code == (200 if shown else 302)
