"""Response security policy over the production assembly.

Every response class the server can produce (HTML, JSON, redirect, static
file, CORS preflight, 404, the rate limiter's 429 and an unhandled 500)
must carry the policy headers exactly once. HSTS appears only when the
effective scheme is https. The opt-in API docs pages get their own policy.
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import AsyncGenerator
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from starlette.types import ASGIApp

from tests.conftest import create_test_app
from valt.server.config import get_settings
from valt.server.middleware.rate_limit import RateLimitMiddleware
from valt.server.middleware.security_headers import DEFAULT_CSP, HSTS

ORIGIN = "https://app.example.com"
PROXY_PEER = "10.0.0.2"

EXPECTED = {
    "content-security-policy": DEFAULT_CSP,
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "strict-origin-when-cross-origin",
}


def _assert_policy(resp: Response, csp: str = DEFAULT_CSP) -> None:
    for name, value in {**EXPECTED, "content-security-policy": csp}.items():
        assert resp.headers.get_list(name) == [value], f"{name} on {resp.request.url}: {resp.headers.get_list(name)}"


def _directives(csp: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for part in csp.split(";"):
        name, *values = part.split()
        out[name] = values
    return out


def _serve(app: FastAPI) -> ASGIApp:
    from valt.server.main import build_asgi_app

    return build_asgi_app(app)


async def _client(
    asgi: ASGIApp, base_url: str = "http://valt.example.com", peer: str = "127.0.0.1"
) -> AsyncGenerator[AsyncClient]:
    transport = ASGITransport(app=asgi, client=(peer, 50000), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url=base_url) as ac:
        yield ac


# ---------------------------------------------------------------------------
# The policy itself
# ---------------------------------------------------------------------------


def test_default_policy_is_strict() -> None:
    directives = _directives(DEFAULT_CSP)
    assert directives["default-src"] == ["'none'"]
    assert directives["script-src"] == ["'self'"]
    assert directives["style-src"] == ["'self'"]
    assert directives["frame-ancestors"] == ["'none'"]
    assert "unsafe" not in DEFAULT_CSP


# ---------------------------------------------------------------------------
# Every response class
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "status", "content_type"),
    [
        ("/cloud/login", 200, "text/html"),
        ("/api/v1/health", 200, "application/json"),
        ("/", 302, None),
        ("/static/dashboard.css", 200, "text/css"),
        ("/static/vendor/htmx/1.9.12/htmx.min.js", 200, "text/javascript"),
        ("/no-such-path", 404, "application/json"),
        ("/static/no-such-file.css", 404, None),
    ],
)
async def test_policy_on_response(path: str, status: int, content_type: str | None) -> None:
    async for ac in _client(_serve(create_test_app())):
        resp = await ac.get(path, follow_redirects=False)
    assert resp.status_code == status
    if content_type:
        assert resp.headers["content-type"].startswith(content_type)
    _assert_policy(resp)
    assert "strict-transport-security" not in resp.headers


@pytest.mark.parametrize("allowed", [True, False])
async def test_policy_on_cors_preflight(monkeypatch: pytest.MonkeyPatch, allowed: bool) -> None:
    monkeypatch.setenv("ALLOWED_ORIGINS", ORIGIN)
    get_settings.cache_clear()
    app = create_test_app()
    async for ac in _client(_serve(app)):
        resp = await ac.options(
            "/api/v1/health",
            headers={
                "Origin": ORIGIN if allowed else "https://other.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
    if allowed:
        assert resp.status_code == 200
        assert resp.headers["access-control-allow-origin"] == ORIGIN
    else:
        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("text/plain")
        assert resp.text == "Disallowed CORS origin"
        assert "x-request-id" in resp.headers
    _assert_policy(resp)


async def test_policy_on_rate_limited_response() -> None:
    from valt.server.main import create_app

    create_test_app()  # test environment
    app = create_app()  # limiter on
    async for ac in _client(_serve(app)):
        first = await ac.get("/api/v1/search", params={"q": "x"})
        node = app.middleware_stack
        while not isinstance(node, RateLimitMiddleware):
            node = node.app
        for bucket in node.buckets.values():
            bucket.tokens = 0
            bucket.refill_rate = 1e-9
        resp = await ac.get("/api/v1/search", params={"q": "x"})
    assert first.status_code == 401
    assert resp.status_code == 429
    _assert_policy(resp)


async def test_policy_on_push_body_limit_rejection(set_sync_limits) -> None:
    """The test app keeps the production push body limit; its 413 gets the policy."""
    from valt.server.middleware.push_body_limit import PushBodyLimitMiddleware

    set_sync_limits(SYNC_MAX_REQUEST_BYTES=5)
    app = create_test_app()
    assert any(m.cls is PushBodyLimitMiddleware for m in app.user_middleware)
    async for ac in _client(_serve(app)):
        resp = await ac.post("/api/v1/sync/push", content=b"longer than five bytes")
    assert resp.status_code == 413
    _assert_policy(resp)


@pytest.mark.parametrize("request_id", [None, "example-request"])
async def test_policy_on_unhandled_error(request_id: str | None) -> None:
    app = create_test_app()

    @app.get("/api/v1/boom")
    @app.get("/cloud/boom")
    async def boom() -> None:
        raise RuntimeError("unexpected failure details")

    headers = {"X-Request-ID": request_id} if request_id else {}
    async for ac in _client(_serve(app)):
        api = await ac.get("/api/v1/boom", headers=headers)
        dashboard = await ac.get("/cloud/boom", headers=headers)
    assert api.json() == {"detail": "Internal Server Error"}
    assert dashboard.text == "Internal Server Error"
    for response in (api, dashboard):
        assert response.status_code == 500
        ids = response.headers.get_list("X-Request-ID")
        assert len(ids) == 1
        if request_id:
            assert ids == [request_id]
        else:
            assert UUID(ids[0]).version == 4
        _assert_policy(response)


async def test_policy_replaces_header_set_by_a_route() -> None:
    """A route-set value never yields a duplicate header."""
    from fastapi.responses import PlainTextResponse

    app = create_test_app()

    @app.get("/framed")
    async def framed() -> PlainTextResponse:
        return PlainTextResponse("x", headers={"X-Frame-Options": "SAMEORIGIN"})

    async for ac in _client(_serve(app)):
        resp = await ac.get("/framed")
    _assert_policy(resp)


# ---------------------------------------------------------------------------
# HSTS gating
# ---------------------------------------------------------------------------


async def test_hsts_on_direct_https() -> None:
    async for ac in _client(_serve(create_test_app()), base_url="https://valt.example.com"):
        resp = await ac.get("/api/v1/health")
    assert resp.headers.get_list("strict-transport-security") == [HSTS]
    assert "includeSubDomains" not in HSTS and "preload" not in HSTS


@pytest.mark.parametrize(
    ("trusted", "peer", "expected"),
    [
        (PROXY_PEER, PROXY_PEER, [HSTS]),
        ("10.0.0.0/24", PROXY_PEER, [HSTS]),
        ("", PROXY_PEER, []),
        (PROXY_PEER, "10.0.9.9", []),
    ],
)
async def test_hsts_follows_trusted_forwarded_proto(
    monkeypatch: pytest.MonkeyPatch, trusted: str, peer: str, expected: list[str]
) -> None:
    monkeypatch.setenv("TRUSTED_PROXY_IPS", trusted)
    get_settings.cache_clear()
    app = create_test_app()
    async for ac in _client(_serve(app), peer=peer):
        resp = await ac.get("/api/v1/health", headers={"X-Forwarded-Proto": "https"})
    assert resp.headers.get_list("strict-transport-security") == expected
    _assert_policy(resp)


# ---------------------------------------------------------------------------
# Opt-in API docs
# ---------------------------------------------------------------------------


def _inline_script_sources(html: str) -> list[str]:
    return [
        "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'"
        for body in re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
    ]


@pytest.mark.parametrize("path", ["/docs", "/docs/oauth2-redirect", "/redoc"])
async def test_docs_pages_get_their_own_narrow_policy(path: str) -> None:
    async for ac in _client(_serve(create_test_app())):
        resp = await ac.get(path)
    assert resp.status_code == 200
    csp = resp.headers["content-security-policy"]
    _assert_policy(resp, csp=csp)
    assert csp != DEFAULT_CSP
    directives = _directives(csp)

    # Scripts: self, the CDN FastAPI loads from, and the hashes of exactly
    # the inline scripts on these pages. No unsafe-inline or unsafe-eval.
    assert "'unsafe-eval'" not in csp
    assert "'unsafe-inline'" not in directives["script-src"]
    assert directives["script-src"][:2] == ["'self'", "https://cdn.jsdelivr.net"]
    for source in _inline_script_sources(resp.text):
        assert source in directives["script-src"], f"inline script on {path} not allowed by hash"
    for url in re.findall(r"<script src=\"([^\"]+)\"", resp.text):
        assert url.startswith("https://cdn.jsdelivr.net/"), url
    for url in re.findall(r"<link[^>]*href=\"(https://[^\"]+)\"", resp.text):
        host = "/".join(url.split("/")[:3])
        assert host in directives["style-src"] + directives["img-src"], url

    assert directives["default-src"] == ["'none'"]
    assert directives["frame-ancestors"] == ["'none'"]
    assert directives["connect-src"] == ["'self'"]


async def test_openapi_json_keeps_default_policy() -> None:
    async for ac in _client(_serve(create_test_app())):
        resp = await ac.get("/openapi.json")
    assert resp.status_code == 200
    _assert_policy(resp)


async def test_docs_disabled_paths_keep_default_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    from valt.server.main import create_app

    create_test_app()  # test environment
    monkeypatch.setenv("ENABLE_DOCS", "false")
    get_settings.cache_clear()
    app = create_app()
    async for ac in _client(_serve(app)):
        resp = await ac.get("/docs")
    assert resp.status_code == 404
    _assert_policy(resp)
