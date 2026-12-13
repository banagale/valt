"""Shared test fixtures for the Valt server test suite."""

from __future__ import annotations

import os
from collections.abc import Callable

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from valt.server.config import Settings, get_settings

# Explicit, valid (>= 32 chars, not a placeholder) secret. Set at import time
# because importing valt.server.main builds the app, which validates it.
TEST_SECRET_KEY = "test-only-secret-key-0123456789abcdef-not-for-production"
os.environ["API_SECRET_KEY"] = TEST_SECRET_KEY


def _configure_test_env() -> None:
    """Set environment variables required for test settings and clear the LRU cache."""
    os.environ["API_SECRET_KEY"] = TEST_SECRET_KEY
    os.environ["REGISTRATION_ENABLED"] = "true"
    os.environ["ENABLE_DOCS"] = "true"
    os.environ["JWT_TOKEN_EXPIRE_HOURS"] = "1"
    os.environ["LOG_LEVEL"] = "warning"
    # Tests run over an ASGI transport (no real HTTPS). Marking the session
    # cookie Secure here would prevent dashboard tests from following the
    # cookie back. Override the production default to false for tests.
    os.environ.setdefault("SESSION_COOKIE_SECURE", "false")
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_settings_cache_around_each_test() -> None:
    """Snapshot env + clear settings cache before each test, restore after.

    Several tests mutate env vars (REGISTRATION_ENABLED,
    SESSION_COOKIE_SECURE) and rely on get_settings.cache_clear(). If a
    test forgets to restore, the leak corrupts later tests. This fixture
    snapshots and restores the relevant subset.
    """
    snapshot_keys = {
        "REGISTRATION_ENABLED",
        "SESSION_COOKIE_SECURE",
        "ENABLE_DOCS",
        "ALLOWED_ORIGINS",
    }
    snapshot = {k: os.environ.get(k) for k in snapshot_keys}
    get_settings.cache_clear()
    yield
    for k, v in snapshot.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    get_settings.cache_clear()


def create_test_app() -> FastAPI:
    """Build the production FastAPI app for tests, with the rate limiter off.

    Every test client shares one address, so the per-IP buckets would drain
    across tests and return spurious 429s. The limiter is removed from this
    app only; tests/test_rate_limit.py and tests/test_security_headers.py
    cover it. Wrap the result in build_asgi_app() to get the served stack.
    """
    from valt.server.main import create_app
    from valt.server.middleware.rate_limit import RateLimitMiddleware

    _configure_test_env()
    app = create_app()
    app.user_middleware = [m for m in app.user_middleware if m.cls is not RateLimitMiddleware]
    return app


@pytest.fixture
def set_sync_limits(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Set sync limits through the environment for the current test."""

    def set_limits(**limits: int) -> None:
        for name, value in limits.items():
            monkeypatch.setenv(name, str(value))
        get_settings.cache_clear()

    return set_limits


@pytest.fixture
def settings() -> Settings:
    """Return a Settings instance with test-safe values."""
    _configure_test_env()
    return get_settings()


@pytest.fixture
def app() -> FastAPI:
    """Return a FastAPI test application."""
    return create_test_app()


@pytest.fixture
async def client(app: FastAPI) -> AsyncClient:
    """Return an httpx AsyncClient bound to the served (wrapped) test app."""
    from valt.server.main import build_asgi_app

    async with AsyncClient(
        transport=ASGITransport(app=build_asgi_app(app)),
        base_url="http://testserver",
    ) as ac:
        yield ac
