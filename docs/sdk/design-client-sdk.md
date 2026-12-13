# Valt Client SDK Design Document

**Date:** 2026-04-02
**Status:** Draft (revision 2, post external review)
**Input:** external research on SDK/CLI patterns, existing codebase

---

## 1. Goals

Build client SDKs that let any CLI tool add Valt cloud sync as a library dependency. The SDKs must:

1. Work as importable libraries (not CLI wrappers)
2. Mirror the server's Pydantic schemas as client-side types
3. Work against any self-hosted server; the server URL is always explicit (no default)
4. Handle auth, cursors, retries, and errors so consuming tools don't have to
5. Be the foundation the CLI itself is built on (CLI wraps SDK)

**First customer:** bloon imports `valt.client` in Python to replace Dropbox sync.

---

## 2. Decisions

### Python only (Node/TS deferred indefinitely)

Python SDK ships with valt 0.2.0. No Node/TS SDK is planned. Rationale: bloon is Python, the server is Python, the existing CLI is Python. There is no JS/TS consumer on the horizon. Building a second SDK for a hypothetical future tool violates the "justified complexity" principle. If a real consumer appears, the design doc includes contract test infrastructure for keeping multiple SDKs in sync.

### Hand-written, not generated

The API surface is 5 endpoints. Code generation (Fern, Stainless, Speakeasy) adds toolchain complexity that isn't justified for a solo maintainer with a small API. Revisit if the API grows past ~15 endpoints or a third language SDK is needed.

### Sync SDK, not async-first

The primary consumers are CLI tools that run synchronous Click commands. The SDK uses `httpx.Client` (sync). An async variant (`AsyncValt`) is a future addition when a consumer needs it (e.g., a FastAPI-based tool). The sync client is simpler to write, test, and reason about.

### Cursor tracking is the caller's responsibility

The SDK returns `next_cursor` from pull responses. The caller (e.g., bloon) persists it however it wants (SQLite table, JSON file, etc.). The SDK does not manage state files. Rationale: every consumer has different storage. A state file in `~/.local/share/valt/` would be wrong for bloon (which tracks cursor in bloon.db).

A convenience helper (`valt.cursor.FileCursorStore`) is provided for simple cases but is not required.

---

## 3. Python SDK Architecture

### 3.1 Package layout and distribution

**The SDK is a separate distribution from the server.** Consumers install `valt` (the slim SDK) and do not pull in FastAPI, SQLAlchemy, Alembic, or any other server dependencies. The server is distributed as `valt-server` (or installed via `valt[server]`).

Monorepo, two distributions:

```
src/valt/
  __init__.py              # version
  client/
    __init__.py            # re-exports: Valt, SyncService, SearchService
    core.py                # Valt class (main client)
    services/
      __init__.py
      sync.py              # SyncService
      search.py            # SearchService
    models.py              # Client-side Pydantic models (mirrors server schemas)
    exceptions.py          # ValtError hierarchy
    config.py              # Config loading (XDG paths)
    cursor.py              # CursorStore protocol + FileCursorStore
  cli.py                   # CLI (rewired to use client)
  server/                  # (existing server code, unchanged)
    ...
```

**pyproject.toml changes:**

The base `valt` package depends only on `httpx` and `pydantic`. Server dependencies move to an extra:

```toml
[project]
name = "valt"
dependencies = [
    "httpx>=0.27",
    "pydantic>=2.10",
    "click>=8.1",
    "rich>=13.0",
]

[project.optional-dependencies]
server = [
    "fastapi>=0.115",
    "uvicorn[standard]>=0.34",
    "sqlalchemy[asyncio]>=2.0",
    # ... all current server deps
]
```

bloon adds `valt` to its dependencies. It gets the client SDK and CLI. It does not get FastAPI.

**Python floor:** The SDK keeps `requires-python = ">=3.13"` (same as bloon). The SDK uses `X | Y` union syntax and other 3.10+ features, and both bloon and the server already require 3.13. Lowering the floor is not worth the syntax constraints for zero current consumers on older Python.

### 3.2 Client initialization

```python
from valt.client import Valt

# Explicit construction (library use) - ALWAYS requires api_key
client = Valt(api_key="vlt_abc123_secret456", base_url="https://valt.example.com")

# From config file (CLI use)
client = Valt.from_config()  # reads ~/.config/valt/config.json

# From environment (CI/deployment use)
client = Valt.from_env()  # reads VALT_API_KEY, VALT_BASE_URL

# Auto-resolve: env vars > config file > error
client = Valt.auto()
```

The `Valt()` constructor is always explicit and requires `api_key`. No magic resolution. Implicit resolution is opt-in via `Valt.auto()`, `Valt.from_env()`, or `Valt.from_config()`.

### 3.3 Resource namespacing

```python
# Sync operations
response = client.sync.push(entries=[...])
response = client.sync.pull(cursor=0, limit=100, producers=["bloon"])
status = client.sync.status()

# Search
results = client.search.query("groceries", kinds=["task"], limit=10)

# Health (convenience, no auth required)
health = client.health()
```

### 3.4 Client-side models

Mirrors `server/schemas.py` but decoupled. Client models are what SDK users import. They map 1:1 to the API JSON but use Python-native types.

```python
# valt/client/models.py
from pydantic import BaseModel, Field
from datetime import datetime
from uuid import UUID

class Entry(BaseModel):
    """An entry to push to Valt."""
    producer: str
    kind: str
    source_id: str
    content: str
    metadata: dict | None = None
    schema_version: int = 1
    is_deleted: bool = False

class PushResponse(BaseModel):
    created: int
    updated: int
    skipped: int
    deleted: int

class SyncEntry(BaseModel):
    """An entry returned from pull."""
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

class PullResponse(BaseModel):
    entries: list[SyncEntry]
    next_cursor: int
    has_more: bool

class SyncStatus(BaseModel):
    total_entries: int
    entries_by_producer: dict[str, int]
    entries_by_kind: dict[str, int]
    highest_change_seq: int

class SearchHit(BaseModel):
    id: UUID
    producer: str
    kind: str
    source_id: str
    content: str
    metadata: dict | None = None
    headline: str

class SearchResponse(BaseModel):
    results: list[SearchHit]
    total: int

class HealthResponse(BaseModel):
    status: str
    version: str
```

### 3.5 Exception hierarchy

```python
# valt/client/exceptions.py

class ValtError(Exception):
    """Base exception for all Valt SDK errors."""
    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        request_id: str | None = None,
        error_code: str | None = None,
        body: dict | None = None,
    ):
        self.status_code = status_code
        self.request_id = request_id
        self.error_code = error_code   # machine-readable: "stale_cursor", "cursor_expired", etc.
        self.body = body               # full parsed response body for programmatic recovery
        super().__init__(message)

    @property
    def retryable(self) -> bool:
        """Whether this error is likely transient and worth retrying."""
        return False  # overridden by retryable subclasses

class ValtAuthError(ValtError):
    """401: Invalid or expired API key."""

class ValtForbiddenError(ValtError):
    """403: Permission denied (CSRF, ownership)."""

class ValtNotFoundError(ValtError):
    """404: Resource not found."""

class ValtValidationError(ValtError):
    """422: Request validation failed. `self.body` contains field-level errors."""

class ValtConflictError(ValtError):
    """409: Idempotency key reused with different body."""

class ValtStaleCursorError(ValtError):
    """Cursor is too old; tombstone window has passed. Client must full-resync (cursor=0).
    Raised when the server indicates the cursor has expired."""

class ValtRateLimitError(ValtError):
    """429: Rate limit exceeded."""
    retryable = True
    def __init__(self, message: str, retry_after: int | None = None, **kwargs):
        self.retry_after = retry_after
        super().__init__(message, **kwargs)

class ValtServerError(ValtError):
    """5xx: Server-side error."""
    retryable = True

class ValtConnectionError(ValtError):
    """Network connectivity failure."""
    retryable = True
```

The `error_code` and `body` fields on the base class enable programmatic recovery without string parsing. For example, bloon's stale-cursor recovery path checks `isinstance(exc, ValtStaleCursorError)` instead of parsing error messages.

### 3.6 Core client implementation

```python
# valt/client/core.py

import httpx
from valt.client.exceptions import (
    ValtError, ValtAuthError, ValtForbiddenError, ValtNotFoundError,
    ValtConflictError, ValtRateLimitError, ValtServerError,
    ValtConnectionError,
)
from valt.client.models import HealthResponse
from valt.client.services.sync import SyncService
from valt.client.services.search import SearchService
from valt.client.config import load_config

class Valt:
    """Valt API client."""

    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,  # required unless http_client is given
        timeout: float = 30.0,
        http_client: httpx.Client | None = None,
    ):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        # If caller passes http_client, it must be fully configured (base_url, auth headers,
        # timeout, redirect policy). The SDK will NOT layer api_key/base_url on top of it.
        # The SDK only manages lifecycle of clients it creates.
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url=self._base_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "User-Agent": f"valt-python/{__version__}",
            },
            timeout=timeout,
        )
        self.sync = SyncService(self._client)
        self.search = SearchService(self._client)

    @classmethod
    def from_config(cls, config_path: str | None = None) -> "Valt":
        """Create client from config file (~/.config/valt/config.json)."""
        config = load_config(config_path)
        return cls(api_key=config["api_key"], base_url=config["server_url"])

    @classmethod
    def from_env(cls) -> "Valt":
        """Create client from VALT_API_KEY and VALT_BASE_URL env vars."""
        import os
        api_key = os.environ.get("VALT_API_KEY")
        if not api_key:
            raise ValtError("VALT_API_KEY environment variable not set")
        base_url = os.environ["VALT_BASE_URL"]  # required, no default
        return cls(api_key=api_key, base_url=base_url)

    @classmethod
    def auto(cls) -> "Valt":
        """Auto-resolve credentials: env vars > config file > error."""
        import os
        api_key = os.environ.get("VALT_API_KEY")
        base_url = os.environ.get("VALT_BASE_URL")
        if api_key:
            return cls.from_env()
        return cls.from_config()

    def health(self) -> HealthResponse:
        """Check server health (no auth required)."""
        resp = self._client.get("/api/v1/health")
        return HealthResponse(**resp.json())

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "Valt":
        return self

    def __exit__(self, *args) -> None:
        self.close()
```

### 3.7 Service implementations

```python
# valt/client/services/sync.py

class SyncService:
    def __init__(self, client: httpx.Client):
        self._client = client

    def push(
        self,
        entries: list[Entry | dict],
        idempotency_key: str | None = None,
    ) -> PushResponse:
        """Push entries to Valt. Accepts Entry objects or raw dicts."""
        payload = {
            "entries": [
                e.model_dump() if isinstance(e, Entry) else e
                for e in entries
            ],
        }
        if idempotency_key:
            payload["idempotency_key"] = idempotency_key
        resp = _request(self._client, "POST", "/api/v1/sync/push", json=payload)
        return PushResponse(**resp.json())

    def pull(
        self,
        cursor: int = 0,
        limit: int = 100,
        producers: list[str] | None = None,
        kinds: list[str] | None = None,
    ) -> PullResponse:
        """Pull entries since cursor."""
        params: dict = {"cursor": cursor, "limit": limit}
        if producers:
            params["producers"] = ",".join(producers)
        if kinds:
            params["kinds"] = ",".join(kinds)
        resp = _request(self._client, "GET", "/api/v1/sync/pull", params=params)
        return PullResponse(**resp.json())

    def iter_pull(
        self,
        cursor: int = 0,
        producers: list[str] | None = None,
        kinds: list[str] | None = None,
        batch_size: int = 1000,
    ) -> Iterator[PullResponse]:
        """Yield PullResponse pages until no more data. Primary pagination primitive.

        Caller controls processing per page and decides when to commit the cursor.
        Guards against non-advancing cursors to prevent infinite loops.
        """
        current_cursor = cursor
        while True:
            page = self.pull(cursor=current_cursor, limit=batch_size, producers=producers, kinds=kinds)
            yield page
            if not page.has_more:
                break
            if page.next_cursor <= current_cursor:
                raise ValtError(f"Cursor did not advance: {page.next_cursor} <= {current_cursor}")
            current_cursor = page.next_cursor

    def pull_all(
        self,
        cursor: int = 0,
        producers: list[str] | None = None,
        kinds: list[str] | None = None,
        batch_size: int = 1000,
    ) -> tuple[list[SyncEntry], int]:
        """Pull all entries since cursor. Convenience wrapper over iter_pull().

        Returns (all_entries, final_cursor). For large datasets, prefer iter_pull()
        to process page-by-page without accumulating everything in memory.
        """
        all_entries: list[SyncEntry] = []
        final_cursor = cursor
        for page in self.iter_pull(cursor=cursor, producers=producers, kinds=kinds, batch_size=batch_size):
            all_entries.extend(page.entries)
            final_cursor = page.next_cursor
        return all_entries, final_cursor

    def status(self) -> SyncStatus:
        """Get sync status for the authenticated tenant."""
        resp = _request(self._client, "GET", "/api/v1/sync/status")
        return SyncStatus(**resp.json())
```

```python
# valt/client/services/search.py

class SearchService:
    def __init__(self, client: httpx.Client):
        self._client = client

    def query(
        self,
        q: str,
        producers: list[str] | None = None,
        kinds: list[str] | None = None,
        limit: int = 50,
    ) -> SearchResponse:
        """Full-text search across entries."""
        params: dict = {"q": q, "limit": limit}
        if producers:
            params["producers"] = ",".join(producers)
        if kinds:
            params["kinds"] = ",".join(kinds)
        resp = _request(self._client, "GET", "/api/v1/search", params=params)
        return SearchResponse(**resp.json())
```

### 3.8 HTTP error mapping

A shared `_request` function handles the HTTP-to-exception mapping:

```python
def _request(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
    """Make an HTTP request and map errors to ValtError subclasses."""
    try:
        resp = client.request(method, url, **kwargs)
    except httpx.ConnectError as exc:
        raise ValtConnectionError("Could not connect to Valt server") from exc
    except httpx.TimeoutException as exc:
        raise ValtConnectionError("Request timed out") from exc

    request_id = resp.headers.get("x-request-id")

    # Only 2xx is success. 3xx redirects are unexpected from an API and should error.
    if 200 <= resp.status_code < 300:
        return resp

    # Parse response body for machine-readable error context
    body: dict = {}
    if resp.headers.get("content-type", "").startswith("application/json"):
        try:
            body = resp.json()
        except Exception:
            body = {}
    error_code = body.get("error") or body.get("error_code")
    detail = body.get("detail", resp.text)
    msg = f"{resp.status_code}: {detail}"
    common = {"status_code": resp.status_code, "request_id": request_id, "error_code": error_code, "body": body}

    match resp.status_code:
        case 401:
            raise ValtAuthError(msg, **common)
        case 403:
            raise ValtForbiddenError(msg, **common)
        case 404:
            raise ValtNotFoundError(msg, **common)
        case 409:
            raise ValtConflictError(msg, **common)
        case 422:
            raise ValtValidationError(msg, **common)
        case 429:
            retry_after = int(resp.headers.get("retry-after", 0)) or None
            raise ValtRateLimitError(msg, retry_after=retry_after, **common)
        case s if s >= 500:
            raise ValtServerError(msg, **common)
        case _:
            raise ValtError(msg, **common)
```

### 3.9 Config loading

```python
# valt/client/config.py
import json
import os
import tempfile
from pathlib import Path

def _config_dir() -> Path:
    """Resolve config directory honoring XDG_CONFIG_HOME."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "valt"
    return Path.home() / ".config" / "valt"

def _default_config_path() -> Path:
    return _config_dir() / "config.json"

def load_config(path: str | None = None) -> dict:
    """Load config from JSON file. Returns dict with 'api_key' and 'server_url'."""
    config_path = Path(path) if path else _default_config_path()
    if not config_path.exists():
        raise FileNotFoundError(f"Valt config not found at {config_path}. Run 'valt init' to set up.")
    with config_path.open() as f:
        return json.load(f)

def save_config(config: dict, path: str | None = None) -> None:
    """Save config atomically with restricted permissions (0600)."""
    config_path = Path(path) if path else _default_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic write: write to temp file then rename
    fd, tmp_path = tempfile.mkstemp(dir=config_path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(config, f, indent=2)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, config_path)
    except Exception:
        os.unlink(tmp_path)
        raise
```

### 3.10 Cursor convenience helper

```python
# valt/client/cursor.py
import json
import os
import tempfile
from pathlib import Path
from typing import Protocol, runtime_checkable

@runtime_checkable
class CursorStore(Protocol):
    """Protocol for cursor persistence. Implement this to store cursors your way."""
    def get(self, key: str = "_default") -> int: ...
    def set(self, cursor: int, key: str = "_default") -> None: ...

class FileCursorStore:
    """File-based cursor persistence with atomic writes. Not required, just convenient.

    Usage pattern (advance cursor only after successful processing):
        store = FileCursorStore("~/.local/share/valt/cursors.json")
        for page in client.sync.iter_pull(cursor=store.get("bloon")):
            process(page.entries)
            store.set(page.next_cursor, "bloon")  # commit after processing
    """

    def __init__(self, path: Path | str):
        self._path = Path(path).expanduser()

    def get(self, key: str = "_default") -> int:
        if not self._path.exists():
            return 0
        data = json.loads(self._path.read_text())
        return data.get(key, 0)

    def set(self, cursor: int, key: str = "_default") -> None:
        data = {}
        if self._path.exists():
            data = json.loads(self._path.read_text())
        data[key] = cursor
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write
        fd, tmp_path = tempfile.mkstemp(dir=self._path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            os.replace(tmp_path, self._path)
        except Exception:
            os.unlink(tmp_path)
            raise
```

---

## 4. CLI Rewiring

After the SDK exists, `cli.py` becomes a thin wrapper:

```python
# Before (current): raw httpx calls in every command
# After: CLI imports and uses the SDK

@cli.command()
def status():
    """Show sync status."""
    client = Valt.from_config()
    data = client.sync.status()
    # ... Rich table rendering ...
```

The CLI adds Rich formatting, interactive prompts, and `--json` output flags. The SDK handles HTTP, auth, errors, and types.

Changes to `cli.py`:
- Remove `load_config`, `save_config`, `auth_headers`, `handle_http_error` (all move to SDK)
- Each command creates `Valt.from_config()` and calls SDK methods
- Error handling: catch `ValtError` subclasses, print user-friendly messages
- Add `--json` flag to all commands for machine-readable output
- `valt init` validates the API key (not just server health): after health check, call `client.sync.status()` to verify the key works. A user who saves a bad key should discover it immediately, not on their first push

---

## 5. Node/TypeScript SDK (deferred indefinitely)

No JS/TS consumer exists or is planned. bloon is Python. Speculative multi-language support is not justified for a solo maintainer. If a Node consumer materializes, the design notes below apply.

**When to revisit:** When a real tool needs to `import` from a JS/TS valt client. Not before.

### Contract tests for multi-SDK parity (when the time comes)

The risk with multiple SDKs is feature drift. The mitigation: a shared test specification in YAML that both SDKs' test suites consume.

```yaml
# tests/sdk-contract/push-basic.yaml
name: push single entry
request:
  method: POST
  path: /api/v1/sync/push
  body:
    entries:
      - { producer: test, kind: note, source_id: "1", content: "hello" }
response:
  status: 200
  body: { created: 1, updated: 0, skipped: 0, deleted: 0 }
```

Python reads these via pytest parametrize + pyyaml. Node reads them via vitest + js-yaml. Same cases, same expectations. Adding a test case to the contract spec fails CI on any SDK that hasn't implemented the feature yet.

This approach is only worth building when a second SDK actually ships. For now, Python SDK tests are sufficient.

### Sketch (for future reference)

- npm: `@valt/sdk` (scoped), zero runtime dependencies (native `fetch`)
- TypeScript-first, ships `.d.ts`, ESM + CJS dual export
- Same resource namespacing: `client.sync.push()`, `client.search.query()`
- Same exception hierarchy: `ValtError > ValtAuthError | ValtRateLimitError | ...`

---

## 6. Auth and Config Conventions

### Config storage (XDG-compliant)

The SDK honors `$XDG_CONFIG_HOME` (default: `~/.config`). Config files are written atomically and set to `0600` permissions to protect API keys.

| Path | Purpose | Permissions |
|------|---------|-------------|
| `$XDG_CONFIG_HOME/valt/config.json` | Server URL, API key | 0600 |

Config file format:
```json
{
  "server_url": "https://valt.example.com",
  "api_key": "vlt_abc123_secret456"
}
```

No separate auth file for v1. The API key is the only credential. When browser-based OAuth login is added later, a `~/.config/valt/tokens.json` with refresh tokens will be split out.

### Environment variable overrides

| Variable | Purpose |
|----------|---------|
| `VALT_API_KEY` | API key (overrides config file) |
| `VALT_BASE_URL` | Server URL (required with `VALT_API_KEY`; no default) |

### API key format

`vlt_<key_id>_<secret>` - already implemented. The `vlt_` prefix enables secret scanning in git hooks and GitHub secret scanning.

### Auth growth path

1. **v1 (now):** API key paste in `valt init`. Config file storage.
2. **v2:** Browser-based OAuth login (RFC 8628) for `valt login`. Receives JWT. API keys still supported for automation/CI.
3. **v3:** Scoped API keys (read-only, write-only, admin) for fine-grained access control.

---

## 7. Sync Protocol (SDK perspective)

### Cursor model

- Server assigns monotonic `change_seq` to every write
- Client tracks cursor (highest `change_seq` seen)
- Pull returns entries where `change_seq > cursor`
- Integer cursor, not opaque (matches current server implementation)

### Push semantics

- `(producer, source_id)` identifies an entry. A changed kind, content, metadata, or schema version updates an existing live entry. Identical live entries are skipped.
- Soft deletes store the incoming kind. Repeated tombstones are skipped. A live push resurrects a tombstone with the incoming kind.
- `idempotency_key` for safe retries of entire batches
- U+0000 in decoded strings, including metadata keys and nested values or the idempotency key, returns `422` (`ValtValidationError`). A batch, content, or metadata limit violation also returns `422`. An oversized raw body returns `413` (`ValtError`).

| Server setting | Default | Measured size |
|----------------|---------|---------------|
| `SYNC_MAX_REQUEST_BYTES` | 10,485,760 (10 MiB) | Raw HTTP body bytes per push, including JSON escaping |
| `SYNC_MAX_BATCH_SIZE` | 1,000 | Entries per push |
| `SYNC_MAX_CONTENT_BYTES` | 1,048,576 (1 MiB) | UTF-8 bytes of decoded content per entry |
| `SYNC_MAX_METADATA_BYTES` | 65,536 (64 KiB) | UTF-8 bytes of compact JSON metadata per entry, without forced ASCII escaping. Null counts as zero bytes. |

### Pull semantics

- Cursor-based, ordered by `change_seq ASC`
- `has_more` flag for pagination
- Tombstones (`is_deleted: true`) included so clients observe deletes
- Filters: `producers`, `kinds`
- A kind change is visible in pulls for the new kind.

### Pagination: `iter_pull` is the primary primitive

`client.sync.iter_pull()` yields `PullResponse` pages one at a time. The caller processes each page and commits the cursor after successful processing. This is the recommended pattern for all sync operations.

`client.sync.pull_all()` is convenience sugar that accumulates all entries in memory. Suitable for small datasets and initial sync, but not for large tenants (100K+ entries on Pro).

The iterator guards against non-advancing cursors to prevent infinite loops.

### Push does not return a cursor

The push response returns counts (`created`, `updated`, `skipped`, `deleted`) but not a change sequence number. To get the current high-water mark after a push, call `client.sync.status()`. This is a deliberate API design: the push is fire-and-forget, and the cursor is only meaningful for pull operations.

**Bootstrap paths (important for initial sync):**

1. **Known-empty remote (first machine, fresh account):** Push all local data, then call `status()` to get the high-water mark. Use that as the pull cursor going forward. Safe because there are no pre-existing remote entries to miss.

2. **Existing or unknown remote (second machine, or unsure):** Pull from cursor=0 first. Rebuild/merge local state from remote entries. Then push any local-only changes. This avoids skipping pre-existing remote entries by seeding the cursor to a high-water mark that predates them.

**Note:** The bloon migration doc says "bloon stores the returned change_seq after initial push." This needs correction per the bootstrap paths above.

### Conflict resolution

Last-write-wins at the server. The SDK does not implement client-side conflict detection for v1. The server's `change_seq` ordering is the source of truth. See `docs/bloon-migration.md` for the conflict state machine.

### Retry policy

The SDK does not auto-retry by default. Consuming tools handle retry logic because they know their tolerance for latency and failure. The exception objects provide enough information (`retry_after` on 429, `request_id` on all errors) for callers to implement their own retry.

If demand arises, a `retries=3` parameter on the `Valt` constructor could add exponential backoff with jitter.

---

## 8. bloon Integration Pattern

How bloon will use the Python SDK :

```python
from valt.client import Valt, Entry

# In bloon's cloud.py
client = Valt.from_config()  # or Valt(api_key=..., base_url=...)

# Push a task
entry = Entry(
    producer="bloon",
    kind="task",
    source_id="pd-42",
    content=json.dumps(task.to_dict()),
    metadata={"project": task.project, "status": task.status, "priority": task.priority},
)
result = client.sync.push(entries=[entry])

# Pull changes
cursor = bloon_db.get_cloud_cursor()
entries, new_cursor = client.sync.pull_all(cursor=cursor, producers=["bloon"])
for entry in entries:
    bloon_db.apply_remote_entry(entry)
bloon_db.set_cloud_cursor(new_cursor)

# Search
hits = client.search.query("groceries", producers=["bloon"], kinds=["task"])
```

---

## 9. Testing Strategy

### SDK unit tests

- Mock `httpx.Client` responses (same pattern as existing server tests)
- Test each service method: correct URL, params, headers, response parsing
- Test error mapping: every HTTP status code maps to the right exception, including:
  - 3xx redirects (should raise, not silently succeed)
  - 418 and other unexpected 4xx
  - 422 validation errors with structured body
  - Malformed JSON bodies with `application/json` content-type
  - HTML/text error responses
  - Missing `x-request-id`
  - Non-integer `Retry-After` header
  - Non-advancing cursors in `iter_pull()`
- Test config loading: env vars, file, missing file, malformed file, XDG_CONFIG_HOME override
- Test `Valt` constructor: explicit only, `from_config()`, `from_env()`, `auto()` resolution
- Test http_client ownership: close() only closes owned clients

### Integration tests (mandatory in CI)

SDK-vs-server integration tests run against the real FastAPI app via explicit ASGI transport (`httpx.AsyncClient(transport=httpx.ASGITransport(app=app))`), no network. The `app=` shortcut was removed in httpx 0.28; use the transport API. These catch model/param drift between hand-written SDK models and the server's actual responses.

- Push/pull round-trip: push entries, pull them back, verify field-level equality
- Search round-trip: push, search, verify headline and metadata
- Status after push: verify counts match
- Error paths: invalid API key, stale cursor, unmapped status (generic `ValtError`)
- `iter_pull()` pagination: push >1 batch worth of entries, verify all pages returned
- Idempotency: push same batch twice, verify skipped counts

These tests use the existing test fixtures (`conftest.py`) and do not require external infrastructure.

### CLI tests

- Existing `test_cli.py` tests updated to mock SDK instead of raw httpx
- Verifies CLI output formatting, `--json` flag, error display

---

## 10. Implementation Steps

1. Create `src/valt/client/` package with `__init__.py`, `core.py`, `models.py`, `exceptions.py`, `config.py`, `cursor.py`
2. Implement `SyncService` and `SearchService` with `_request` error mapping
3. Write SDK unit tests (target: full coverage of happy path + all error codes)
4. Rewire `cli.py` to use `Valt.from_config()` + SDK methods
5. Update existing CLI tests
6. Run full test suite (`pytest`, `ruff`, `mypy`)
7. Update `docs/api-reference.md` with SDK usage examples
8. Commit as single feature branch, then an external review

No new dependencies. The SDK uses `httpx` and `pydantic`, both already in `pyproject.toml`.

---

## 11. What This Does NOT Cover

- **Async client:** Deferred. Add `AsyncValt` when a consumer needs it. Models and exceptions are already transport-agnostic.
- **Durable retry queue:** bloon implements its own push queue in SQLite. The SDK is online-only. Optional in-process transient retries (429, 5xx, connection failures with exponential backoff) are a near-term addition via a `retries=3` constructor parameter.
- **Webhook/event subscriptions:** Not in scope for sync SDK.
- **Admin SDK methods:** Not needed by tool consumers. Dashboard-only.
- **Code generation:** Not justified for 5 endpoints and a solo maintainer.
- **OpenAPI spec:** Not worth maintaining for 5 endpoints. If a second SDK appears, promote to first-class artifact and use it as the source of truth for types and contract tests.
