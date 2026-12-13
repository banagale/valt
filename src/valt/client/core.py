"""Valt API client."""

from __future__ import annotations

import json
import logging
import os

import httpx

from valt import __version__
from valt.client.config import load_config
from valt.client.exceptions import ValtConnectionError, ValtError
from valt.client.models import HealthResponse
from valt.client.services.search import SearchService
from valt.client.services.sync import SyncService
from valt.client.transport import parse_response, request

logger = logging.getLogger(__name__)


MISSING_BASE_URL = (
    "No Valt server URL configured. Pass base_url=... to Valt(), set VALT_BASE_URL, "
    "or run `valt init --server URL --key KEY`."
)


class Valt:
    """Valt API client.

    Usage::

        client = Valt(api_key="vlt_...", base_url="https://valt.example.com")
        result = client.sync.push(entries=[...])
        page = client.sync.pull(cursor=0)
        hits = client.search.query("groceries")
    """

    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        timeout: float = 30.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        # There is no default server: a self-hosted URL must always be explicit.
        if not (base_url and base_url.strip()) and http_client is None:
            raise ValtError(MISSING_BASE_URL)
        self._api_key = api_key
        self._base_url = (base_url or "").strip().rstrip("/")
        # If caller passes http_client, it must be fully configured (base_url,
        # auth headers, timeout, redirect policy).  The SDK will NOT layer
        # api_key/base_url on top.  Only manages lifecycle of clients it creates.
        self._owns_client = http_client is None
        try:
            self._client = http_client or httpx.Client(
                base_url=self._base_url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "User-Agent": f"valt-python/{__version__}",
                },
                timeout=timeout,
                follow_redirects=False,
            )
        except httpx.InvalidURL as exc:
            raise ValtConnectionError(f"Invalid Valt server URL: {exc}") from exc
        self.sync = SyncService(self._client)
        self.search = SearchService(self._client)

    # ------------------------------------------------------------------
    # Factory methods
    # ------------------------------------------------------------------

    @classmethod
    def from_config(cls, config_path: str | None = None) -> Valt:
        """Create client from config file (``~/.config/valt/config.json``)."""
        try:
            config = load_config(config_path)
        except OSError as exc:
            raise ValtError(str(exc)) from exc
        except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
            raise ValtError(f"Invalid Valt config JSON: {exc}") from exc

        if not isinstance(config, dict):
            raise ValtError("Invalid Valt config: expected a JSON object")

        api_key = config.get("api_key")
        if not isinstance(api_key, str) or not api_key:
            raise ValtError("Invalid Valt config: expected non-empty 'api_key'")

        server_url = config.get("server_url")
        if not isinstance(server_url, str) or not server_url.strip():
            raise ValtError(f"Invalid Valt config: expected non-empty 'server_url'. {MISSING_BASE_URL}")
        return cls(api_key=api_key, base_url=server_url)

    @classmethod
    def from_env(cls) -> Valt:
        """Create client from ``VALT_API_KEY`` and ``VALT_BASE_URL`` env vars."""
        api_key = os.environ.get("VALT_API_KEY")
        if not api_key:
            raise ValtError("VALT_API_KEY environment variable not set")
        base_url = os.environ.get("VALT_BASE_URL")
        if not base_url:
            raise ValtError(f"VALT_BASE_URL environment variable not set. {MISSING_BASE_URL}")
        return cls(api_key=api_key, base_url=base_url)

    @classmethod
    def auto(cls) -> Valt:
        """Auto-resolve credentials: env vars > config file > error.

        With ``VALT_API_KEY`` set, ``VALT_BASE_URL`` must be set too.
        """
        if os.environ.get("VALT_API_KEY"):
            return cls.from_env()
        return cls.from_config()

    # ------------------------------------------------------------------
    # Convenience
    # ------------------------------------------------------------------

    def health(self) -> HealthResponse:
        """Check server health (no auth required)."""
        resp = request(self._client, "GET", "/api/v1/health")
        return parse_response(resp, HealthResponse)

    def check_version(self) -> str | None:
        """Check server version and warn if major version differs.

        Returns the server version string, or ``None`` on failure.
        """
        try:
            h = self.health()
        except ValtError:
            return None
        server_major = h.version.split(".")[0] if h.version else None
        client_major = __version__.split(".")[0]
        if server_major and server_major != client_major:
            logger.warning(
                "Server version %s differs from SDK version %s (major version mismatch)",
                h.version,
                __version__,
            )
        return h.version

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Close the underlying HTTP client (only if SDK-owned)."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> Valt:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
