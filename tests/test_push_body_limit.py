"""Wire limits for push requests and their middleware ordering."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from tests.test_sync import _build_app_with_auth_override, _make_entry
from valt.server.main import build_asgi_app, create_app
from valt.server.middleware.push_body_limit import PushBodyLimitMiddleware
from valt.server.middleware.rate_limit import RateLimitMiddleware

PUSH_PATH = "/api/v1/sync/push"


def _chunk(body: bytes, more_body: bool = False) -> Message:
    return {"type": "http.request", "body": body, "more_body": more_body}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "chunks", "status_code", "reads", "forwarded"),
    [
        ([(b"content-length", b"6")], [], 413, 0, []),
        ([(b"content-length", b"1")], [_chunk(b"abc", True), _chunk(b"def", True)], 413, 2, []),
        ([], [_chunk(b"abc", True), _chunk(b"def")], 413, 2, []),
        ([], [_chunk(b"abc", True), _chunk(b"de")], 200, 2, [b"abcde"]),
        ([(b"content-length", b"5")], [_chunk(b"abcde")], 200, 1, [b"abcde"]),
        ([], [_chunk(b"abc", True), {"type": "http.disconnect"}], 400, 2, []),
    ],
)
async def test_push_body_limit_reads_and_replays(
    headers: list[tuple[bytes, bytes]],
    chunks: list[Message],
    status_code: int,
    reads: int,
    forwarded: list[bytes],
) -> None:
    received: list[bytes] = []

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        message = await receive()
        assert message["type"] == "http.request" and not message["more_body"]
        received.append(message["body"])
        await Response()(scope, receive, send)

    send = AsyncMock()
    receive = AsyncMock(side_effect=chunks)
    scope = {"type": "http", "path": PUSH_PATH, "method": "POST", "headers": headers}
    await PushBodyLimitMiddleware(downstream, max_bytes=5)(scope, receive, send)
    assert send.await_args_list[0].args[0]["status"] == status_code
    assert received == forwarded
    assert receive.await_count == reads


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path"), [("POST", "/example"), ("GET", PUSH_PATH)])
async def test_push_body_limit_only_applies_to_push(set_sync_limits, method: str, path: str) -> None:
    set_sync_limits(SYNC_MAX_REQUEST_BYTES=1)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://example.test") as client:
        response = await client.request(method, path, content=b"too long")
    assert response.status_code == (405 if path == PUSH_PATH else 404)


@pytest.mark.asyncio
async def test_production_push_413_headers_and_rate_limit_precedence(
    monkeypatch: pytest.MonkeyPatch, set_sync_limits
) -> None:
    set_sync_limits(SYNC_MAX_REQUEST_BYTES=5)
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://example.test")
    monkeypatch.setitem(RateLimitMiddleware.LIMITS, PUSH_PATH, (1, 1 / 60))
    headers = {"Origin": "https://example.test", "X-Request-ID": "example-request"}
    served = build_asgi_app(create_app())
    async with AsyncClient(transport=ASGITransport(app=served), base_url="http://example.test") as client:
        response = await client.post(PUSH_PATH, content=b"invalid JSON", headers=headers)
        throttled = await client.post(PUSH_PATH, content=b"invalid JSON", headers=headers)

    assert response.status_code == 413
    assert response.json() == {"detail": "Push body exceeds 5 bytes"}
    assert response.headers["X-Request-ID"] == "example-request"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert response.headers["Access-Control-Allow-Origin"] == "https://example.test"
    assert throttled.status_code == 429
    assert int(throttled.headers["Retry-After"]) > 0


@pytest.mark.asyncio
async def test_push_parses_body_at_configured_wire_limit(set_sync_limits) -> None:
    body = b'{"entries":[]}'
    set_sync_limits(SYNC_MAX_REQUEST_BYTES=len(body))
    async with AsyncClient(
        transport=ASGITransport(app=_build_app_with_auth_override()), base_url="http://example.test"
    ) as client:
        response = await client.post(PUSH_PATH, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 200
    assert response.json()["created"] == 0


@pytest.mark.asyncio
async def test_default_limits_accept_large_escaped_batch() -> None:
    chunk_bytes = 786_500
    small_bytes = 16
    final_chunk_bytes = 4 * 1_048_576 - 5 * chunk_bytes - 94 * small_bytes
    sizes = [chunk_bytes] * 5 + [final_chunk_bytes] + [small_bytes] * 94
    entries = [
        _make_entry(producer="example", source_id=f"stream\x1f{i}", content="\\" * size) for i, size in enumerate(sizes)
    ]
    body = json.dumps({"entries": entries}, separators=(",", ":")).encode()
    assert len(body) > 8 * 1_048_576
    async with AsyncClient(
        transport=ASGITransport(app=_build_app_with_auth_override()), base_url="http://example.test"
    ) as client:
        response = await client.post(PUSH_PATH, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 200, response.text
    assert response.json()["created"] == 100
