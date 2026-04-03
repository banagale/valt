"""Sync service: push, pull, iter_pull, pull_all, status."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

import httpx

from valt.client.exceptions import ValtError
from valt.client.models import (
    Entry,
    PullResponse,
    PushResponse,
    SyncEntry,
    SyncStatus,
)
from valt.client.transport import request


class SyncService:
    """Namespace for ``/api/v1/sync/*`` operations."""

    def __init__(self, client: httpx.Client) -> None:
        self._client = client

    def push(
        self,
        entries: Sequence[Entry | dict[str, Any]],
        idempotency_key: str | None = None,
    ) -> PushResponse:
        """Push entries to Valt. Accepts :class:`Entry` objects or raw dicts."""
        payload: dict[str, object] = {
            "entries": [
                e.model_dump() if isinstance(e, Entry) else e for e in entries
            ],
        }
        if idempotency_key:
            payload["idempotency_key"] = idempotency_key
        resp = request(self._client, "POST", "/api/v1/sync/push", json=payload)
        return PushResponse(**resp.json())

    def pull(
        self,
        cursor: int = 0,
        limit: int = 100,
        producers: list[str] | None = None,
        kinds: list[str] | None = None,
    ) -> PullResponse:
        """Pull entries since *cursor*."""
        params: dict[str, object] = {"cursor": cursor, "limit": limit}
        if producers:
            params["producers"] = ",".join(producers)
        if kinds:
            params["kinds"] = ",".join(kinds)
        resp = request(self._client, "GET", "/api/v1/sync/pull", params=params)
        return PullResponse(**resp.json())

    def iter_pull(
        self,
        cursor: int = 0,
        producers: list[str] | None = None,
        kinds: list[str] | None = None,
        batch_size: int = 1000,
    ) -> Iterator[PullResponse]:
        """Yield :class:`PullResponse` pages until exhausted.

        Guards against non-advancing cursors to prevent infinite loops.
        """
        current_cursor = cursor
        while True:
            page = self.pull(
                cursor=current_cursor,
                limit=batch_size,
                producers=producers,
                kinds=kinds,
            )
            yield page
            if not page.has_more:
                break
            if page.next_cursor <= current_cursor:
                raise ValtError(
                    f"Cursor did not advance: {page.next_cursor} <= {current_cursor}"
                )
            current_cursor = page.next_cursor

    def pull_all(
        self,
        cursor: int = 0,
        producers: list[str] | None = None,
        kinds: list[str] | None = None,
        batch_size: int = 1000,
    ) -> tuple[list[SyncEntry], int]:
        """Pull all entries since *cursor*.

        Returns ``(entries, final_cursor)``. For large datasets, prefer
        :meth:`iter_pull` to avoid accumulating everything in memory.
        """
        all_entries: list[SyncEntry] = []
        final_cursor = cursor
        for page in self.iter_pull(
            cursor=cursor,
            producers=producers,
            kinds=kinds,
            batch_size=batch_size,
        ):
            all_entries.extend(page.entries)
            final_cursor = page.next_cursor
        return all_entries, final_cursor

    def status(self) -> SyncStatus:
        """Get sync status for the authenticated tenant."""
        resp = request(self._client, "GET", "/api/v1/sync/status")
        return SyncStatus(**resp.json())
