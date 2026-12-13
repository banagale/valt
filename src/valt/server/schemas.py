from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, BaseModel, EmailStr, Field, field_validator

from valt.server.services.passwords import validate_new_password

# A password being set (register, change): 8 to 72 UTF-8 bytes.
NewPassword = Annotated[str, AfterValidator(validate_new_password)]

# An account email (register, login, change): a valid address, stored and
# matched with the whole address lowercased.
Email = Annotated[EmailStr, AfterValidator(str.lower)]

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


class RegisterRequest(BaseModel):
    email: Email
    password: NewPassword


class LoginRequest(BaseModel):
    email: Email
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


def _validate_sync_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("U+0000 is not allowed")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Must be valid UTF-8 text") from None
    return value


SyncText = Annotated[str, AfterValidator(_validate_sync_text)]
SyncIdempotencyKey = Annotated[SyncText, Field(min_length=1, max_length=255)]


class SyncEntryIn(BaseModel):
    producer: SyncText = Field(min_length=1, max_length=100)
    kind: SyncText = Field(min_length=1, max_length=100)
    source_id: SyncText = Field(min_length=1, max_length=255)
    content: SyncText
    metadata: dict[str, object] | None = None
    schema_version: int = 1
    is_deleted: bool = False

    @field_validator("metadata")
    @classmethod
    def _validate_metadata_text(cls, value: dict[str, object] | None) -> dict[str, object] | None:
        pending: list[object] = [value]
        while pending:
            item = pending.pop()
            if isinstance(item, str):
                _validate_sync_text(item)
            elif isinstance(item, dict):
                pending.extend(item)
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
        return value


class SyncPushRequest(BaseModel):
    entries: list[SyncEntryIn]
    idempotency_key: SyncIdempotencyKey | None = None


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
    metadata: dict[str, object] | None = None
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


class SyncStatusResponse(BaseModel):
    total_entries: int
    entries_by_producer: dict[str, int]
    entries_by_kind: dict[str, int]
    highest_change_seq: int


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


class SearchResult(BaseModel):
    id: UUID
    producer: str
    kind: str
    source_id: str
    content: str
    metadata: dict[str, object] | None = None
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
