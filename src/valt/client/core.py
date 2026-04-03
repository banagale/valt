"""Valt API client."""

from __future__ import annotations

import json
import logging
import os

import httpx

from valt import __version__
from valt.client.config import load_config
from valt.client.exceptions import ValtError
from valt.client.models import HealthResponse
from valt.client.services.search import SearchService
from valt.client.services.sync import SyncService
from valt.client.transport import request

logger = logging.getLogger(__name__)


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
        base_url: str = "https://valt.example.com",
        timeout: float = 30.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        # If caller passes http_client, it must be fully configured (base_url,
        # auth headers, timeout, redirect policy).  The SDK will NOT layer
        # api_key/base_url on top.  Only manages lifecycle of clients it creates.
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url=self._base_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "User-Agent": f"valt-python/{__version__}",
            },
            timeout=timeout,
            follow_redirects=False,
        )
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
        except FileNotFoundError as exc:
            raise ValtError(str(exc)) from exc
        except json.JSONDecodeError as exc:
            raise ValtError(f"Invalid Valt config JSON: {exc}") from exc

        api_key = config.get("api_key")
        if not isinstance(api_key, str) or not api_key:
            raise ValtError("Invalid Valt config: expected non-empty 'api_key'")

        return cls(
            api_key=api_key,
            base_url=config.get("server_url", "https://valt.example.com"),
        )

    @classmethod
    def from_env(cls) -> Valt:
        """Create client from ``VALT_API_KEY`` and ``VALT_BASE_URL`` env vars."""
        api_key = os.environ.get("VALT_API_KEY")
        if not api_key:
            raise ValtError("VALT_API_KEY environment variable not set")
        base_url = os.environ.get("VALT_BASE_URL", "https://valt.example.com")
        return cls(api_key=api_key, base_url=base_url)

    @classmethod
    def auto(cls) -> Valt:
        """Auto-resolve credentials: env vars > config file > error."""
        api_key = os.environ.get("VALT_API_KEY")
        base_url = os.environ.get("VALT_BASE_URL")
        if api_key:
            return cls(api_key=api_key, base_url=base_url or "https://valt.example.com")
        return cls.from_config()

    # ------------------------------------------------------------------
    # Convenience
    # ------------------------------------------------------------------

    def health(self) -> HealthResponse:
        """Check server health (no auth required)."""
        resp = request(self._client, "GET", "/api/v1/health")
        return HealthResponse(**resp.json())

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
