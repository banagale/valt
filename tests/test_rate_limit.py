"""Tests for the rate limit middleware."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from valt.server.middleware.rate_limit import RateLimitMiddleware


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware)

    @app.post("/api/v1/auth/register")
    async def register() -> dict:
        return {"ok": True}

    @app.post("/api/v1/auth/register/{suffix}")
    async def register_suffix(suffix: str) -> dict:
        return {"ok": True}

    @app.get("/cloud/login")
    async def login_page() -> dict:
        return {"ok": True}

    @app.post("/cloud/login")
    async def login_submit() -> dict:
        return {"ok": True}

    @app.get("/unlimited")
    async def unlimited() -> dict:
        return {"ok": True}

    return app


def _middleware(app: FastAPI) -> RateLimitMiddleware:
    """Return the live RateLimitMiddleware instance from the built stack."""
    node = app.middleware_stack
    while node is not None and not isinstance(node, RateLimitMiddleware):
        node = getattr(node, "app", None)
    assert node is not None
    return node


@pytest.fixture
async def rl_client():
    app = _build_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        yield ac, app


@pytest.mark.asyncio
async def test_exhausted_bucket_returns_429_with_retry_after(rl_client) -> None:
    client, _ = rl_client
    for _ in range(5):
        assert (await client.post("/api/v1/auth/register")).status_code == 200
    resp = await client.post("/api/v1/auth/register")
    assert resp.status_code == 429
    assert resp.json() == {"detail": "Rate limit exceeded"}
    assert int(resp.headers["Retry-After"]) >= 1


@pytest.mark.asyncio
async def test_bucket_keyed_on_prefix_not_full_path(rl_client) -> None:
    client, app = rl_client
    for i in range(5):
        assert (await client.post(f"/api/v1/auth/register/{i}")).status_code == 200
    # A new suffix must not get a fresh bucket.
    assert (await client.post("/api/v1/auth/register/fresh")).status_code == 429
    assert len(_middleware(app).buckets) == 1


@pytest.mark.asyncio
async def test_dashboard_login_post_is_limited_but_get_is_not(rl_client) -> None:
    client, _ = rl_client
    for _ in range(10):
        assert (await client.post("/cloud/login")).status_code == 200
    assert (await client.post("/cloud/login")).status_code == 429
    assert (await client.get("/cloud/login")).status_code == 200


@pytest.mark.asyncio
async def test_idle_buckets_are_evicted(rl_client) -> None:
    client, app = rl_client
    await client.post("/api/v1/auth/register")
    mw = _middleware(app)
    assert len(mw.buckets) == 1
    # Age the bucket past its refill window and force a sweep.
    for bucket in mw.buckets.values():
        bucket.last_refill -= 3600
    mw._last_sweep -= 3600
    await client.post("/cloud/login")
    assert list(mw.buckets) == ["127.0.0.1:/cloud/login"]


@pytest.mark.asyncio
async def test_unlisted_paths_are_not_limited(rl_client) -> None:
    client, app = rl_client
    for _ in range(200):
        assert (await client.get("/unlimited")).status_code == 200
    assert _middleware(app).buckets == {}
