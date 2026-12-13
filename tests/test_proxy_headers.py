"""TRUSTED_PROXY_IPS: parsing, startup refusal and forwarded-header trust.

Forwarded scheme and client address must be honoured only from the peers an
operator lists. Everything else (the default empty list, any other peer)
keeps the socket peer's scheme and address, so a client cannot forge its
way past the same-origin check or into another client's rate-limit bucket.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.types import ASGIApp
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from valt.server.config import get_settings, parse_trusted_proxy_ips
from valt.server.middleware.rate_limit import RateLimitMiddleware

PROXY_PEER = "10.0.0.2"
OTHER_PEER = "10.0.9.9"
FORWARDED_CLIENT = "192.0.2.10"
PUBLIC_ORIGIN = "https://valt.example.com"


def _build(monkeypatch: pytest.MonkeyPatch, trusted: str) -> tuple[FastAPI, ASGIApp]:
    from valt.server.main import build_asgi_app, create_app

    monkeypatch.setenv("TRUSTED_PROXY_IPS", trusted)
    monkeypatch.setenv("ALLOWED_ORIGINS", "")
    get_settings.cache_clear()
    app = create_app()
    return app, build_asgi_app(app)


async def _client(asgi: ASGIApp, peer: str) -> AsyncGenerator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=asgi, client=(peer, 50000)),
        base_url="http://valt.example.com",
    ) as ac:
        yield ac


def _forwarded(proto: str = "https") -> dict[str, str]:
    return {"X-Forwarded-Proto": proto, "X-Forwarded-For": FORWARDED_CLIENT}


# ---------------------------------------------------------------------------
# Parsing and startup refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", []),
        ("  ", []),
        ("10.0.0.2", ["10.0.0.2"]),
        ("172.18.0.0/16", ["172.18.0.0/16"]),
        ("fd00::1", ["fd00::1"]),
        ("fd00::/64", ["fd00::/64"]),
        (" 10.0.0.2 , 172.18.0.0/16 ,", ["10.0.0.2", "172.18.0.0/16"]),
    ],
)
def test_parse_accepts_addresses_and_networks(value: str, expected: list[str]) -> None:
    assert parse_trusted_proxy_ips(value) == expected


@pytest.mark.parametrize(
    ("value", "fragment"),
    [
        ("*", "'*'"),
        ("10.0.0.2,*", "'*'"),
        ("proxy.example.com", "'proxy.example.com'"),
        ("10.0.0.256", "'10.0.0.256'"),
        ("10.0.0.2/33", "'10.0.0.2/33'"),
        # Host bits set: uvicorn would silently treat it as a literal.
        ("10.0.0.2/24", "'10.0.0.2/24'"),
    ],
)
def test_parse_refuses_wildcard_and_malformed(value: str, fragment: str) -> None:
    with pytest.raises(RuntimeError, match="TRUSTED_PROXY_IPS") as excinfo:
        parse_trusted_proxy_ips(value)
    assert fragment in str(excinfo.value)


@pytest.mark.parametrize("value", ["*", "not-an-address"])
def test_create_app_refuses_bad_trust(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    from valt.server.main import create_app

    monkeypatch.setenv("TRUSTED_PROXY_IPS", value)
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="TRUSTED_PROXY_IPS"):
        create_app()


def test_empty_trust_adds_no_proxy_layer(monkeypatch: pytest.MonkeyPatch) -> None:
    _, asgi = _build(monkeypatch, "")
    node: object = asgi
    while node is not None:
        assert not isinstance(node, ProxyHeadersMiddleware)
        node = getattr(node, "app", None)


# ---------------------------------------------------------------------------
# Same-origin check (scheme)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("trusted", [PROXY_PEER, "10.0.0.0/24"])
async def test_trusted_proxy_scheme_satisfies_same_origin(monkeypatch: pytest.MonkeyPatch, trusted: str) -> None:
    """A trusted proxy's https claim makes the public https origin same-origin."""
    _, asgi = _build(monkeypatch, trusted)
    async for ac in _client(asgi, PROXY_PEER):
        resp = await ac.post("/cloud/logout", headers={"Origin": PUBLIC_ORIGIN, **_forwarded()})
    assert resp.status_code == 302


@pytest.mark.parametrize(("trusted", "peer"), [("", PROXY_PEER), (PROXY_PEER, OTHER_PEER)])
async def test_untrusted_scheme_claim_is_ignored(monkeypatch: pytest.MonkeyPatch, trusted: str, peer: str) -> None:
    """Empty trust, or a peer outside the list, keeps the socket scheme (http)."""
    _, asgi = _build(monkeypatch, trusted)
    async for ac in _client(asgi, peer):
        resp = await ac.post("/cloud/logout", headers={"Origin": PUBLIC_ORIGIN, **_forwarded()})
    assert resp.status_code == 403


async def test_empty_trust_with_allowed_origin_still_accepts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Homeserver setup: no proxy trust, the https origin listed in ALLOWED_ORIGINS."""
    _, asgi = _build(monkeypatch, "")
    monkeypatch.setenv("ALLOWED_ORIGINS", PUBLIC_ORIGIN)
    get_settings.cache_clear()
    async for ac in _client(asgi, PROXY_PEER):
        via_proxy = await ac.post("/cloud/logout", headers={"Origin": PUBLIC_ORIGIN})
        direct = await ac.post("/cloud/logout", headers={"Origin": "http://valt.example.com"})
    assert via_proxy.status_code == 302
    assert direct.status_code == 302


# ---------------------------------------------------------------------------
# Rate-limit keying (client address)
# ---------------------------------------------------------------------------


def _limiter(app: FastAPI) -> RateLimitMiddleware:
    node = app.middleware_stack
    while node is not None and not isinstance(node, RateLimitMiddleware):
        node = getattr(node, "app", None)
    assert node is not None
    return node


@pytest.mark.parametrize(
    ("trusted", "peer", "expected_client"),
    [
        (PROXY_PEER, PROXY_PEER, FORWARDED_CLIENT),
        ("10.0.0.0/24", PROXY_PEER, FORWARDED_CLIENT),
        ("", PROXY_PEER, PROXY_PEER),
        (PROXY_PEER, OTHER_PEER, OTHER_PEER),
    ],
)
async def test_rate_limit_keys_on_trusted_client_address(
    monkeypatch: pytest.MonkeyPatch, trusted: str, peer: str, expected_client: str
) -> None:
    app, asgi = _build(monkeypatch, trusted)
    async for ac in _client(asgi, peer):
        resp = await ac.get("/api/v1/search", params={"q": "x"}, headers=_forwarded())
    # No API key: the route refuses, but the limiter has already counted it.
    assert resp.status_code == 401
    assert set(_limiter(app).buckets) == {f"{expected_client}:/api/v1/search"}
