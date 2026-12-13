"""Tests for the valt.client SDK."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from valt.client import (
    CursorStore,
    Entry,
    FileCursorStore,
    Valt,
    ValtAuthError,
    ValtConflictError,
    ValtConnectionError,
    ValtError,
    ValtForbiddenError,
    ValtNotFoundError,
    ValtRateLimitError,
    ValtResponseError,
    ValtServerError,
    ValtStaleCursorError,
    ValtValidationError,
)
from valt.client.config import load_config, save_config
from valt.client.transport import request as sdk_request

# ---------------------------------------------------------------------------
# Exception hierarchy
# ---------------------------------------------------------------------------


class TestExceptions:
    def test_base_error_fields(self) -> None:
        err = ValtError("fail", status_code=500, request_id="req-1", error_code="server_error", body={"detail": "fail"})
        assert err.status_code == 500
        assert err.request_id == "req-1"
        assert err.error_code == "server_error"
        assert err.body == {"detail": "fail"}
        assert err.retryable is False

    def test_retryable_errors(self) -> None:
        assert ValtRateLimitError("rate", retry_after=30).retryable is True
        assert ValtServerError("down", status_code=500).retryable is True
        assert ValtConnectionError("timeout").retryable is True

    def test_non_retryable_errors(self) -> None:
        assert ValtAuthError("bad key").retryable is False
        assert ValtForbiddenError("denied").retryable is False
        assert ValtNotFoundError("gone").retryable is False
        assert ValtValidationError("invalid").retryable is False
        assert ValtConflictError("conflict").retryable is False

    def test_rate_limit_retry_after(self) -> None:
        err = ValtRateLimitError("slow down", retry_after=60)
        assert err.retry_after == 60


# ---------------------------------------------------------------------------
# Transport: error mapping
# ---------------------------------------------------------------------------


class TestTransport:
    def _mock_response(self, status: int, body: dict | None = None, headers: dict[str, str] | None = None) -> MagicMock:
        resp = MagicMock(spec=httpx.Response)
        resp.status_code = status
        resp.text = json.dumps(body or {})
        resp.headers = {"content-type": "application/json", **(headers or {})}
        resp.json.return_value = body or {}
        return resp

    def test_success_200(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(200, {"ok": True})
        resp = sdk_request(client, "GET", "/test")
        assert resp.status_code == 200

    def test_success_201(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(201, {"created": True})
        resp = sdk_request(client, "POST", "/test")
        assert resp.status_code == 201

    def test_3xx_raises(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(301, {})
        with pytest.raises(ValtError, match="301"):
            sdk_request(client, "GET", "/test")

    def test_401_raises_auth(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(401, {"detail": "Invalid API key"})
        with pytest.raises(ValtAuthError):
            sdk_request(client, "GET", "/test")

    def test_402_raises_generic_error_with_context(self) -> None:
        client = MagicMock(spec=httpx.Client)
        body = {"error": "example_error", "detail": "payment required"}
        client.request.return_value = self._mock_response(402, body, {"x-request-id": "req-402"})
        with pytest.raises(ValtError) as exc_info:
            sdk_request(client, "GET", "/test")
        err = exc_info.value
        assert type(err) is ValtError
        assert err.status_code == 402
        assert err.request_id == "req-402"
        assert err.error_code == "example_error"
        assert err.body == body

    def test_403_raises_forbidden(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(403, {"detail": "CSRF"})
        with pytest.raises(ValtForbiddenError):
            sdk_request(client, "GET", "/test")

    def test_404_raises_not_found(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(404, {"detail": "not found"})
        with pytest.raises(ValtNotFoundError):
            sdk_request(client, "GET", "/test")

    def test_409_raises_conflict(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(409, {"detail": "idempotency conflict"})
        with pytest.raises(ValtConflictError):
            sdk_request(client, "GET", "/test")

    def test_409_with_stale_cursor_code_raises_stale_cursor(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(409, {"error": "stale_cursor", "detail": "Cursor is ahead"})
        with pytest.raises(ValtStaleCursorError) as exc_info:
            sdk_request(client, "GET", "/api/v1/sync/pull")
        assert exc_info.value.status_code == 409
        assert exc_info.value.error_code == "stale_cursor"

    def test_422_raises_validation(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(422, {"detail": [{"loc": ["body", "email"]}]})
        with pytest.raises(ValtValidationError):
            sdk_request(client, "GET", "/test")

    def test_429_raises_rate_limit(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(429, {"detail": "rate limited"}, {"retry-after": "30"})
        with pytest.raises(ValtRateLimitError) as exc_info:
            sdk_request(client, "GET", "/test")
        assert exc_info.value.retry_after == 30

    def test_429_non_integer_retry_after(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(429, {}, {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})
        with pytest.raises(ValtRateLimitError) as exc_info:
            sdk_request(client, "GET", "/test")
        assert exc_info.value.retry_after is None

    def test_500_raises_server_error(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(500, {"detail": "internal"})
        with pytest.raises(ValtServerError):
            sdk_request(client, "GET", "/test")

    def test_418_raises_generic(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(418, {"detail": "teapot"})
        with pytest.raises(ValtError) as exc_info:
            sdk_request(client, "GET", "/test")
        assert exc_info.value.status_code == 418

    def test_connect_error(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.side_effect = httpx.ConnectError("refused")
        with pytest.raises(ValtConnectionError):
            sdk_request(client, "GET", "/test")

    def test_timeout_error(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.side_effect = httpx.ReadTimeout("timeout")
        with pytest.raises(ValtConnectionError):
            sdk_request(client, "GET", "/test")

    def test_html_error_response(self) -> None:
        client = MagicMock(spec=httpx.Client)
        resp = MagicMock(spec=httpx.Response)
        resp.status_code = 502
        resp.text = "<html>Bad Gateway</html>"
        resp.headers = {"content-type": "text/html"}
        client.request.return_value = resp
        with pytest.raises(ValtServerError):
            sdk_request(client, "GET", "/test")

    def test_error_preserves_request_id(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(500, {"detail": "fail"}, {"x-request-id": "req-abc123"})
        with pytest.raises(ValtServerError) as exc_info:
            sdk_request(client, "GET", "/test")
        assert exc_info.value.request_id == "req-abc123"

    def test_error_preserves_error_code(self) -> None:
        client = MagicMock(spec=httpx.Client)
        client.request.return_value = self._mock_response(409, {"error": "example_conflict"})
        with pytest.raises(ValtConflictError) as exc_info:
            sdk_request(client, "GET", "/test")
        assert exc_info.value.error_code == "example_conflict"

    @pytest.mark.parametrize("failure", [httpx.ReadError, httpx.RemoteProtocolError, httpx.ReadTimeout])
    def test_sdk_maps_httpx_failures(self, failure: type[httpx.RequestError]) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            raise failure("interrupted", request=req)

        with httpx.Client(base_url="https://valt.example.com", transport=httpx.MockTransport(handler)) as http:
            client = Valt(api_key="vlt_example_0000", http_client=http)
            with pytest.raises(ValtConnectionError) as exc_info:
                client.sync.pull()
        assert isinstance(exc_info.value.__cause__, failure)
        assert exc_info.value.status_code is None
        assert exc_info.value.request_id is None

    @pytest.mark.parametrize(
        ("status", "content", "error", "message"),
        [
            (200, b"OK", ValtResponseError, "invalid JSON"),
            (200, b"{}", ValtResponseError, "does not match PullResponse"),
            (200, b"[]", ValtResponseError, "does not match PullResponse"),
            (503, b"[]", ValtServerError, "503"),
            (503, b"null", ValtServerError, "503"),
            (503, b"invalid-json", ValtServerError, "503"),
            (422, b'{"detail":[{"loc":null,"msg":"Invalid value"}]}', ValtValidationError, "Invalid value"),
        ],
    )
    def test_sdk_maps_invalid_response_bodies(
        self, status: int, content: bytes, error: type[ValtError], message: str
    ) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                status, content=content, headers={"Content-Type": "application/json", "X-Request-ID": "example-request"}
            )

        with httpx.Client(base_url="https://valt.example.com", transport=httpx.MockTransport(handler)) as http:
            client = Valt(api_key="vlt_example_0000", http_client=http)
            with pytest.raises(error, match=message) as exc_info:
                client.sync.pull()
        assert exc_info.value.status_code == status
        assert exc_info.value.request_id == "example-request"
        if error is ValtServerError:
            assert exc_info.value.body is None


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestConfig:
    def test_load_config(self, tmp_path: Path) -> None:
        cfg = {"api_key": "vlt_test", "server_url": "https://valt.example.com"}
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps(cfg))
        loaded = load_config(str(config_file))
        assert loaded["api_key"] == "vlt_test"

    def test_load_config_missing(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_config(str(tmp_path / "nonexistent.json"))

    def test_save_config_atomic(self, tmp_path: Path) -> None:
        cfg = {"api_key": "vlt_test", "server_url": "https://valt.example.com"}
        config_file = tmp_path / "valt" / "config.json"
        save_config(cfg, str(config_file))
        assert config_file.exists()
        loaded = json.loads(config_file.read_text())
        assert loaded["api_key"] == "vlt_test"
        # Check permissions (Unix only)
        assert oct(config_file.stat().st_mode & 0o777) == "0o600"

    def test_xdg_config_home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        from valt.client.config import _config_dir

        assert _config_dir() == tmp_path / "valt"


# ---------------------------------------------------------------------------
# Cursor store
# ---------------------------------------------------------------------------


class TestCursorStore:
    def test_file_cursor_store_roundtrip(self, tmp_path: Path) -> None:
        store = FileCursorStore(tmp_path / "cursors.json")
        assert store.get("example") == 0
        store.set(42, "example")
        assert store.get("example") == 42
        store.set(100, "other")
        assert store.get("example") == 42
        assert store.get("other") == 100

    def test_file_cursor_store_default_key(self, tmp_path: Path) -> None:
        store = FileCursorStore(tmp_path / "cursors.json")
        store.set(10)
        assert store.get() == 10

    def test_file_cursor_store_protocol(self) -> None:
        assert isinstance(FileCursorStore("/tmp/test"), CursorStore)


# ---------------------------------------------------------------------------
# Valt client construction
# ---------------------------------------------------------------------------


class TestValtClient:
    def test_invalid_base_url(self) -> None:
        with pytest.raises(ValtConnectionError, match="Invalid Valt server URL"):
            Valt(api_key="vlt_example_0000", base_url="https://valt.example.com:invalid")

    def test_from_config_rejects_non_object(self, tmp_path: Path) -> None:
        config = tmp_path / "config.json"
        config.write_text("[]")

        with pytest.raises(ValtError, match="expected a JSON object"):
            Valt.from_config(str(config))

    def test_explicit_construction(self) -> None:
        client = Valt(api_key="vlt_test", base_url="https://example.com")
        assert client._api_key == "vlt_test"
        assert client._base_url == "https://example.com"
        assert client._owns_client is True
        client.close()

    def test_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VALT_API_KEY", "vlt_env_key")
        monkeypatch.setenv("VALT_BASE_URL", "https://env.example.com")
        client = Valt.from_env()
        assert client._api_key == "vlt_env_key"
        assert client._base_url == "https://env.example.com"
        client.close()

    def test_from_env_missing_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("VALT_API_KEY", raising=False)
        with pytest.raises(ValtError, match="VALT_API_KEY"):
            Valt.from_env()

    def test_from_config(self, tmp_path: Path) -> None:
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({"api_key": "vlt_cfg", "server_url": "https://cfg.example.com"}))
        client = Valt.from_config(str(config_file))
        assert client._api_key == "vlt_cfg"
        client.close()

    def test_auto_prefers_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VALT_API_KEY", "vlt_env")
        monkeypatch.setenv("VALT_BASE_URL", "https://env.example.com")
        client = Valt.auto()
        assert client._api_key == "vlt_env"
        client.close()

    def test_auto_falls_back_to_config(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("VALT_API_KEY", raising=False)
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({"api_key": "vlt_cfg", "server_url": "https://cfg.example.com"}))
        with patch("valt.client.config.default_config_path", return_value=config_file):
            client = Valt.auto()
        assert client._api_key == "vlt_cfg"
        client.close()

    def test_missing_base_url_fails_with_guidance(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """There is no default server: every entry point must name one."""
        with pytest.raises(ValtError, match="VALT_BASE_URL"):
            Valt(api_key="vlt_test")
        with pytest.raises(ValtError, match="valt init --server"):
            Valt(api_key="vlt_test", base_url="  ")

        monkeypatch.setenv("VALT_API_KEY", "vlt_env")
        monkeypatch.delenv("VALT_BASE_URL", raising=False)
        with pytest.raises(ValtError, match="VALT_BASE_URL environment variable not set"):
            Valt.from_env()
        with pytest.raises(ValtError, match="VALT_BASE_URL"):
            Valt.auto()

        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({"api_key": "vlt_cfg"}))
        with pytest.raises(ValtError, match="server_url"):
            Valt.from_config(str(config_file))

    def test_external_http_client_not_closed(self) -> None:
        ext_client = MagicMock(spec=httpx.Client)
        client = Valt(api_key="vlt_test", http_client=ext_client)
        assert client._owns_client is False
        client.close()
        ext_client.close.assert_not_called()

    def test_context_manager(self) -> None:
        with Valt(api_key="vlt_test", base_url="https://valt.example.com") as client:
            assert client._owns_client is True
        # client.close() called by __exit__


# ---------------------------------------------------------------------------
# Entry model
# ---------------------------------------------------------------------------


class TestSyncStatus:
    def test_status_parses_entry_aggregates(self) -> None:
        body = {
            "total_entries": 3,
            "entries_by_producer": {"example": 3},
            "entries_by_kind": {"task": 2, "note": 1},
            "highest_change_seq": 9,
        }

        def handler(req: httpx.Request) -> httpx.Response:
            assert req.url.path == "/api/v1/sync/status"
            return httpx.Response(200, json=body)

        http = httpx.Client(base_url="https://valt.example.com", transport=httpx.MockTransport(handler))
        with Valt(api_key="vlt_test", http_client=http) as client:
            status = client.sync.status()

        assert status.total_entries == 3
        assert status.entries_by_producer == {"example": 3}
        assert status.entries_by_kind == {"task": 2, "note": 1}
        assert status.highest_change_seq == 9
        assert status.model_dump() == body


class TestModels:
    def test_entry_defaults(self) -> None:
        e = Entry(producer="example", kind="task", source_id="pd-1", content="{}")
        assert e.schema_version == 1
        assert e.is_deleted is False
        assert e.metadata is None

    def test_entry_validation(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            Entry(producer="", kind="task", source_id="1", content="x")


def test_sdk_push_sends_empty_idempotency_key_for_server_validation() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert json.loads(req.content) == {"entries": [], "idempotency_key": ""}
        return httpx.Response(422, json={"detail": [{"loc": ["body", "idempotency_key"], "msg": "Too short"}]})

    with (
        httpx.Client(base_url="https://valt.example.com", transport=httpx.MockTransport(handler)) as http,
        pytest.raises(ValtValidationError) as exc_info,
    ):
        Valt(api_key="vlt_test", http_client=http).sync.push([], idempotency_key="")
    assert exc_info.value.status_code == 422


def test_sdk_pull_all_does_not_retry_rate_limits() -> None:
    requests = []

    def handler(req: httpx.Request) -> httpx.Response:
        requests.append(req)
        return httpx.Response(429, headers={"Retry-After": "1"})

    with (
        httpx.Client(base_url="https://valt.example.com", transport=httpx.MockTransport(handler)) as http,
        pytest.raises(ValtRateLimitError) as exc_info,
    ):
        Valt(api_key="vlt_test", http_client=http).sync.pull_all()
    assert exc_info.value.retry_after == 1
    assert len(requests) == 1
