"""Tests for Pydantic schema validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from valt.server.config import Settings
from valt.server.schemas import LoginRequest, RegisterRequest, SyncEntryIn, SyncPushRequest

# ---------------------------------------------------------------------------
# SyncEntryIn validation
# ---------------------------------------------------------------------------


def test_sync_entry_in_requires_producer() -> None:
    """SyncEntryIn raises ValidationError when 'producer' is missing."""
    with pytest.raises(ValidationError):
        SyncEntryIn(kind="note", source_id="s1", content="hello")  # type: ignore[call-arg]


def test_sync_entry_in_requires_kind() -> None:
    """SyncEntryIn raises ValidationError when 'kind' is missing."""
    with pytest.raises(ValidationError):
        SyncEntryIn(producer="prod", source_id="s1", content="hello")  # type: ignore[call-arg]


def test_sync_entry_in_requires_source_id() -> None:
    """SyncEntryIn raises ValidationError when 'source_id' is missing."""
    with pytest.raises(ValidationError):
        SyncEntryIn(producer="prod", kind="note", content="hello")  # type: ignore[call-arg]


def test_sync_entry_in_requires_content() -> None:
    """SyncEntryIn raises ValidationError when 'content' is missing."""
    with pytest.raises(ValidationError):
        SyncEntryIn(producer="prod", kind="note", source_id="s1")  # type: ignore[call-arg]


def test_sync_entry_in_valid_minimal() -> None:
    """SyncEntryIn accepts the minimal set of required fields."""
    entry = SyncEntryIn(producer="prod", kind="note", source_id="s1", content="hello")
    assert entry.producer == "prod"
    assert entry.kind == "note"
    assert entry.source_id == "s1"
    assert entry.content == "hello"


def test_sync_entry_in_default_schema_version() -> None:
    """SyncEntryIn defaults schema_version to 1."""
    entry = SyncEntryIn(producer="prod", kind="note", source_id="s1", content="hello")
    assert entry.schema_version == 1


def test_sync_entry_in_default_is_deleted() -> None:
    """SyncEntryIn defaults is_deleted to False."""
    entry = SyncEntryIn(producer="prod", kind="note", source_id="s1", content="hello")
    assert entry.is_deleted is False


def test_sync_entry_in_default_metadata_is_none() -> None:
    """SyncEntryIn defaults metadata to None."""
    entry = SyncEntryIn(producer="prod", kind="note", source_id="s1", content="hello")
    assert entry.metadata is None


def test_sync_entry_in_accepts_custom_schema_version() -> None:
    """SyncEntryIn accepts an explicit schema_version."""
    entry = SyncEntryIn(producer="prod", kind="note", source_id="s1", content="hello", schema_version=3)
    assert entry.schema_version == 3


def test_sync_entry_in_accepts_metadata_dict() -> None:
    """SyncEntryIn accepts a dict for metadata."""
    entry = SyncEntryIn(
        producer="prod",
        kind="note",
        source_id="s1",
        content="hello",
        metadata={"key": "value"},
    )
    assert entry.metadata == {"key": "value"}


def test_sync_entry_in_accepts_is_deleted_true() -> None:
    """SyncEntryIn accepts is_deleted=True."""
    entry = SyncEntryIn(producer="prod", kind="note", source_id="s1", content="", is_deleted=True)
    assert entry.is_deleted is True


# ---------------------------------------------------------------------------
# SyncPushRequest validation
# ---------------------------------------------------------------------------


def test_sync_push_request_requires_entries() -> None:
    """SyncPushRequest raises ValidationError when 'entries' is missing."""
    with pytest.raises(ValidationError):
        SyncPushRequest()  # type: ignore[call-arg]


def test_sync_push_request_accepts_empty_entries_list() -> None:
    """SyncPushRequest accepts an empty entries list."""
    req = SyncPushRequest(entries=[])
    assert req.entries == []


def test_sync_push_request_idempotency_key_optional() -> None:
    """SyncPushRequest allows idempotency_key to be absent."""
    req = SyncPushRequest(entries=[])
    assert req.idempotency_key is None


def test_sync_push_request_accepts_idempotency_key() -> None:
    """SyncPushRequest accepts an idempotency_key string."""
    req = SyncPushRequest(entries=[], idempotency_key="my-key-abc123")
    assert req.idempotency_key == "my-key-abc123"


def test_sync_push_request_rejects_empty_idempotency_key() -> None:
    with pytest.raises(ValidationError) as exc:
        SyncPushRequest(entries=[], idempotency_key="")
    (error,) = exc.value.errors()
    assert error["loc"] == ("idempotency_key",)
    assert error["ctx"]["min_length"] == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("producer", "example\x00"),
        ("kind", "note\x00"),
        ("source_id", "entry-1\x00"),
        ("content", "hello\x00"),
        ("metadata", {"items": [{"example\x00": "value"}]}),
        ("metadata", {"items": [{"example": ["value\x00"]}]}),
    ],
)
def test_sync_entry_rejects_nul(field: str, value: object) -> None:
    entry = {"producer": "example", "kind": "note", "source_id": "entry-1", "content": ""}
    with pytest.raises(ValidationError, match="U\\+0000") as exc:
        SyncEntryIn.model_validate({**entry, field: value})
    assert exc.value.errors()[0]["loc"] == (field,)


@pytest.mark.parametrize(
    "key",
    ["SYNC_MAX_REQUEST_BYTES", "SYNC_MAX_BATCH_SIZE", "SYNC_MAX_CONTENT_BYTES", "SYNC_MAX_METADATA_BYTES"],
)
def test_sync_limit_reads_positive_env_values(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    for value in (1, 20_000_000):
        monkeypatch.setenv(key, str(value))
        assert getattr(Settings(), key) == value
    for value in (0, -1):
        monkeypatch.setenv(key, str(value))
        with pytest.raises(ValidationError, match=key):
            Settings()


# ---------------------------------------------------------------------------
# RegisterRequest validation
# ---------------------------------------------------------------------------


def test_register_request_requires_valid_email() -> None:
    """RegisterRequest raises ValidationError for an invalid email address."""
    with pytest.raises(ValidationError):
        RegisterRequest(email="not-an-email", password="validpass123")


def test_register_request_requires_email_with_domain() -> None:
    """RegisterRequest raises ValidationError for an email missing a TLD."""
    with pytest.raises(ValidationError):
        RegisterRequest(email="user@localhost", password="validpass123")


def test_register_request_enforces_min_password_length() -> None:
    """RegisterRequest raises ValidationError when password is shorter than 8 chars."""
    with pytest.raises(ValidationError):
        RegisterRequest(email="user@example.com", password="short")


def test_register_request_rejects_7_char_password() -> None:
    """RegisterRequest raises ValidationError for a 7-character password."""
    with pytest.raises(ValidationError):
        RegisterRequest(email="user@example.com", password="1234567")


def test_register_request_accepts_8_char_password() -> None:
    """RegisterRequest accepts an 8-character password (exactly at the minimum)."""
    req = RegisterRequest(email="user@example.com", password="12345678")
    assert req.password == "12345678"


def test_register_request_accepts_valid_inputs() -> None:
    """RegisterRequest accepts a valid email and password."""
    req = RegisterRequest(email="alice@example.com", password="securepassword")
    assert req.email == "alice@example.com"
    assert req.password == "securepassword"


def test_register_request_email_is_lowercased() -> None:
    """RegisterRequest lowercases the whole address, local part included."""
    req = RegisterRequest(email="Alice@Example.COM", password="securepassword")
    assert req.email == "alice@example.com"


def test_login_request_email_is_lowercased() -> None:
    req = LoginRequest(email="Alice@Example.COM", password="x")
    assert req.email == "alice@example.com"
