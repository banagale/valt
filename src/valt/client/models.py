"""Client-side Pydantic models mirroring the Valt API."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Push
# ---------------------------------------------------------------------------


class Entry(BaseModel):
    """An entry to push to Valt."""

    producer: str = Field(min_length=1, max_length=100)
    kind: str = Field(min_length=1, max_length=100)
    source_id: str = Field(min_length=1, max_length=255)
    content: str
    metadata: dict[str, object] | None = None
    schema_version: int = 1
    is_deleted: bool = False


class PushResponse(BaseModel):
    """Response from a sync push operation."""

    created: int
    updated: int
    skipped: int
    deleted: int


# ---------------------------------------------------------------------------
# Pull
# ---------------------------------------------------------------------------


class SyncEntry(BaseModel):
    """An entry returned from pull."""

    id: UUID
    change_seq: int
    producer: str
    kind: str
    source_id: str
    content: str
    metadata: dict[str, object] | None = None
    schema_version: int
    version: int
    is_deleted: bool
    created_at: datetime
    updated_at: datetime


class PullResponse(BaseModel):
    """Response from a sync pull operation."""

    entries: list[SyncEntry]
    next_cursor: int
    has_more: bool


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


class DeviceInfo(BaseModel):
    """A registered device."""

    device_id: str
    name: str
    last_seen_at: datetime | None = None
    created_at: datetime


class SyncStatus(BaseModel):
    """Aggregate sync status for a tenant."""

    total_entries: int
    entries_by_producer: dict[str, int]
    entries_by_kind: dict[str, int]
    highest_change_seq: int
    devices: list[DeviceInfo]


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


class SearchHit(BaseModel):
    """A single search result."""

    id: UUID
    producer: str
    kind: str
    source_id: str
    content: str
    metadata: dict[str, object] | None = None
    headline: str


class SearchResponse(BaseModel):
    """Response from a search query."""

    results: list[SearchHit]
    total: int


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


class HealthResponse(BaseModel):
    """Server health check response."""

    status: str
    version: str
