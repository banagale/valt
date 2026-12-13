"""Search service: full-text search across entries."""

from __future__ import annotations

import httpx

from valt.client.models import SearchResponse
from valt.client.transport import parse_response, request


class SearchService:
    """Namespace for ``/api/v1/search`` operations."""

    def __init__(self, client: httpx.Client) -> None:
        self._client = client

    def query(
        self,
        q: str,
        producers: list[str] | None = None,
        kinds: list[str] | None = None,
        limit: int = 50,
    ) -> SearchResponse:
        """Full-text search across entries."""
        params: dict[str, object] = {"q": q, "limit": limit}
        if producers:
            params["producers"] = ",".join(producers)
        if kinds:
            params["kinds"] = ",".join(kinds)
        resp = request(self._client, "GET", "/api/v1/search", params=params)
        return parse_response(resp, SearchResponse)
