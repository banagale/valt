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
    os.environ["ENABLE_REGISTRATION"] = "true"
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

    Several tests mutate env vars (ENABLE_REGISTRATION,
    SESSION_COOKIE_SECURE) and rely on get_settings.cache_clear(). If a
    test forgets to restore, the leak corrupts later tests. This fixture
    snapshots and restores the relevant subset.
    """
    snapshot_keys = {
        "ENABLE_REGISTRATION",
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
    """Create a FastAPI app configured for tests.

    Identical to create_app() but with the rate-limit middleware replaced by a
    no-op pass-through so individual tests are not throttled.
    """
    from fastapi import Request
    from fastapi.middleware.cors import CORSMiddleware
    from starlette.responses import Response

    import valt
    from valt.server.middleware.request_id import RequestIDMiddleware
    from valt.server.routers import account, auth, dashboard, health, search, sync

    _configure_test_env()
    settings = get_settings()

    app = FastAPI(
        title="Valt (test)",
        version=valt.__version__,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )

    # Security headers (same as production)
    @app.middleware("http")
    async def add_security_headers(request: Request, call_next) -> Response:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    # Request ID middleware (harmless in tests)
    app.add_middleware(RequestIDMiddleware)

    # No rate-limit middleware in tests -- every test client shares one IP, so
    # the per-IP buckets would drain across tests and return spurious 429s.
    # The middleware itself is covered by tests/test_rate_limit.py.

    origins = [o.strip() for o in settings.ALLOWED_ORIGINS.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(account.router)
    app.include_router(sync.router)
    app.include_router(search.router)
    app.include_router(dashboard.router)

    # Mount static so the dashboard's `<link rel="stylesheet" href="/static/...">`
    # references don't 404 in tests. Templates pull this URL but tests don't
    # follow it; FastAPI just needs the route registered.
    from pathlib import Path

    from fastapi.staticfiles import StaticFiles

    static_dir = Path(__file__).resolve().parent.parent / "src" / "valt" / "server" / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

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
    """Return an httpx AsyncClient bound to the test app."""
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as ac:
        yield ac
