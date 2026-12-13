"""Valt client SDK.

Usage::

    from valt.client import Valt, Entry

    client = Valt(api_key="vlt_...", base_url="https://valt.example.com")
    client.sync.push(entries=[Entry(producer="example", kind="task", source_id="pd-1", content="{}")])
"""

from valt.client.config import default_config_path, load_config, save_config
from valt.client.core import Valt
from valt.client.cursor import CursorStore, FileCursorStore
from valt.client.exceptions import (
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
from valt.client.models import (
    Entry,
    HealthResponse,
    PullResponse,
    PushResponse,
    SearchHit,
    SearchResponse,
    SyncEntry,
    SyncStatus,
)

__all__ = [
    "CursorStore",
    "Entry",
    "FileCursorStore",
    "HealthResponse",
    "PullResponse",
    "PushResponse",
    "SearchHit",
    "SearchResponse",
    "SyncEntry",
    "SyncStatus",
    "Valt",
    "ValtAuthError",
    "ValtConflictError",
    "ValtConnectionError",
    "ValtError",
    "ValtForbiddenError",
    "ValtNotFoundError",
    "ValtRateLimitError",
    "ValtResponseError",
    "ValtServerError",
    "ValtStaleCursorError",
    "ValtValidationError",
    "default_config_path",
    "load_config",
    "save_config",
]
