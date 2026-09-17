from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, BaseModel, EmailStr, Field

from valt.server.services.passwords import validate_new_password

# A password being set (register, change): 8 to 72 UTF-8 bytes.
NewPassword = Annotated[str, AfterValidator(validate_new_password)]

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


class RegisterRequest(BaseModel):
    email: EmailStr
    password: NewPassword


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class ApiKeyResponse(BaseModel):
    id: UUID
    key_id: str
    name: str
    created_at: datetime
    last_used_at: datetime | None = None

    model_config = {"from_attributes": True}


class ApiKeyCreated(ApiKeyResponse):
    """Returned only on creation, includes the full key (shown once)."""

    full_key: str


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


class SyncEntryIn(BaseModel):
    producer: str = Field(min_length=1, max_length=100)
    kind: str = Field(min_length=1, max_length=100)
    source_id: str = Field(min_length=1, max_length=255)
    content: str = Field(max_length=1_048_576)  # 1MB
    metadata: dict[str, object] | None = None
    schema_version: int = 1
    is_deleted: bool = False


class SyncPushRequest(BaseModel):
    entries: list[SyncEntryIn]
    idempotency_key: str | None = Field(default=None, max_length=255)


class SyncPushResponse(BaseModel):
    created: int
    updated: int
    skipped: int
    deleted: int


class SyncEntryOut(BaseModel):
    id: UUID
    change_seq: int
    producer: str
    kind: str
    source_id: str
    content: str
    metadata: dict | None = None
    schema_version: int
    version: int
    is_deleted: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class SyncPullResponse(BaseModel):
    entries: list[SyncEntryOut]
    next_cursor: int
    has_more: bool


class DeviceStatus(BaseModel):
    device_id: str
    name: str
    last_seen_at: datetime | None = None
    created_at: datetime


class SyncStatusResponse(BaseModel):
    total_entries: int
    entries_by_producer: dict[str, int]
    entries_by_kind: dict[str, int]
    highest_change_seq: int
    devices: list[DeviceStatus]


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


class SearchResult(BaseModel):
    id: UUID
    producer: str
    kind: str
    source_id: str
    content: str
    metadata: dict | None = None
    headline: str


class SearchResponse(BaseModel):
    results: list[SearchResult]
    total: int


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


class HealthResponse(BaseModel):
    status: str
    version: str
