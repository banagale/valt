# Valt Client SDK Design Document

**Date:** 2026-04-02
**Status:** Draft
**Covers:** vl-49 (SDK architecture) and vl-50 (Python + Node/TS specification)
**Input:** `docs/sdk/research-sdk-cli-patterns.md` (external research), existing codebase

---

## 1. Goals

Build client SDKs that let any CLI tool add Valt cloud sync as a library dependency. The SDKs must:

1. Work as importable libraries (not CLI wrappers)
2. Mirror the server's Pydantic schemas as client-side types
3. Support both valt.example.com (hosted) and self-hosted servers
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

### 3.1 Package layout

The SDK lives inside the existing `valt` package. No separate PyPI package. Consumers install `valt` and import `valt.client`.

```
src/valt/
  __init__.py              # version
  cli.py                   # CLI (rewired to use client)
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
    cursor.py              # FileCursorStore convenience helper
  server/                  # (existing server code, unchanged)
    ...
```

### 3.2 Client initialization

```python
from valt.client import Valt

# Explicit construction (library use)
client = Valt(api_key="vlt_abc123_secret456", base_url="https://valt.example.com")

# From config file (CLI use)
client = Valt.from_config()  # reads ~/.config/valt/config.json

# From environment (CI/deployment use)
client = Valt.from_env()  # reads VALT_API_KEY, VALT_BASE_URL
```

Resolution order for `Valt()` with no arguments: env vars > config file > error.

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
    devices: list[dict]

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
    def __init__(self, message: str, status_code: int | None = None, request_id: str | None = None):
        self.status_code = status_code
        self.request_id = request_id
        super().__init__(message)

class ValtAuthError(ValtError):
    """401: Invalid or expired API key."""

class ValtForbiddenError(ValtError):
    """403: Permission denied (CSRF, ownership)."""

class ValtNotFoundError(ValtError):
    """404: Resource not found."""

class ValtConflictError(ValtError):
    """409: Idempotency key reused with different body."""

class ValtPlanLimitError(ValtError):
    """402: Plan limit exceeded."""
    def __init__(self, message: str, limit: str, current: int, max_allowed: int, **kwargs):
        self.limit = limit
        self.current = current
        self.max_allowed = max_allowed
        super().__init__(message, **kwargs)

class ValtRateLimitError(ValtError):
    """429: Rate limit exceeded."""
    def __init__(self, message: str, retry_after: int | None = None, **kwargs):
        self.retry_after = retry_after
        super().__init__(message, **kwargs)

class ValtServerError(ValtError):
    """5xx: Server-side error."""

class ValtConnectionError(ValtError):
    """Network connectivity failure."""
```

### 3.6 Core client implementation

```python
# valt/client/core.py

import httpx
from valt.client.exceptions import (
    ValtError, ValtAuthError, ValtForbiddenError, ValtNotFoundError,
    ValtConflictError, ValtPlanLimitError, ValtRateLimitError, ValtServerError,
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
        base_url: str = "https://valt.example.com",
        timeout: float = 30.0,
        http_client: httpx.Client | None = None,
    ):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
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
        return cls(api_key=config["api_key"], base_url=config.get("server_url", "https://valt.example.com"))

    @classmethod
    def from_env(cls) -> "Valt":
        """Create client from VALT_API_KEY and VALT_BASE_URL env vars."""
        import os
        api_key = os.environ.get("VALT_API_KEY")
        if not api_key:
            raise ValtError("VALT_API_KEY environment variable not set")
        base_url = os.environ.get("VALT_BASE_URL", "https://valt.example.com")
        return cls(api_key=api_key, base_url=base_url)

    def health(self) -> HealthResponse:
        """Check server health (no auth required)."""
        resp = self._client.get("/api/v1/health")
        return HealthResponse(**resp.json())

    def close(self) -> None:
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

    def pull_all(
        self,
        cursor: int = 0,
        producers: list[str] | None = None,
        kinds: list[str] | None = None,
        batch_size: int = 1000,
    ) -> tuple[list[SyncEntry], int]:
        """Pull all entries since cursor, following pagination. Returns (entries, final_cursor)."""
        all_entries: list[SyncEntry] = []
        current_cursor = cursor
        while True:
            page = self.pull(cursor=current_cursor, limit=batch_size, producers=producers, kinds=kinds)
            all_entries.extend(page.entries)
            current_cursor = page.next_cursor
            if not page.has_more:
                break
        return all_entries, current_cursor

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

    if resp.status_code < 400:
        return resp

    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    detail = body.get("detail", resp.text)
    msg = f"{resp.status_code}: {detail}"

    match resp.status_code:
        case 401:
            raise ValtAuthError(msg, status_code=401, request_id=request_id)
        case 402:
            raise ValtPlanLimitError(
                msg, limit=body.get("limit", ""), current=body.get("current", 0),
                max_allowed=body.get("max", 0), status_code=402, request_id=request_id,
            )
        case 403:
            raise ValtForbiddenError(msg, status_code=403, request_id=request_id)
        case 404:
            raise ValtNotFoundError(msg, status_code=404, request_id=request_id)
        case 409:
            raise ValtConflictError(msg, status_code=409, request_id=request_id)
        case 429:
            retry_after = int(resp.headers.get("retry-after", 0)) or None
            raise ValtRateLimitError(msg, retry_after=retry_after, status_code=429, request_id=request_id)
        case s if s >= 500:
            raise ValtServerError(msg, status_code=s, request_id=request_id)
        case _:
            raise ValtError(msg, status_code=resp.status_code, request_id=request_id)
```

### 3.9 Config loading

```python
# valt/client/config.py
import json
from pathlib import Path

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "valt" / "config.json"

def load_config(path: str | None = None) -> dict:
    """Load config from JSON file. Returns dict with 'api_key' and 'server_url'."""
    config_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not config_path.exists():
        raise FileNotFoundError(f"Valt config not found at {config_path}. Run 'valt init' to set up.")
    with config_path.open() as f:
        return json.load(f)

def save_config(config: dict, path: str | None = None) -> None:
    """Save config to JSON file."""
    config_path = Path(path) if path else DEFAULT_CONFIG_PATH
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with config_path.open("w") as f:
        json.dump(config, f, indent=2)
```

### 3.10 Cursor convenience helper

```python
# valt/client/cursor.py
import json
from pathlib import Path

class FileCursorStore:
    """Simple file-based cursor persistence. Not required, just convenient."""

    def __init__(self, path: Path | str):
        self._path = Path(path)

    def get(self, producer: str = "_default") -> int:
        if not self._path.exists():
            return 0
        data = json.loads(self._path.read_text())
        return data.get(producer, 0)

    def set(self, cursor: int, producer: str = "_default") -> None:
        data = {}
        if self._path.exists():
            data = json.loads(self._path.read_text())
        data[producer] = cursor
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(data))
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

### Config storage (XDG)

| Path | Purpose | Permissions |
|------|---------|-------------|
| `~/.config/valt/config.json` | Server URL, API key | 0600 |

Config file format:
```json
{
  "server_url": "https://valt.example.com",
  "api_key": "vlt_abc123_secret456"
}
```

No separate auth file for v1. The API key is the only credential. When OAuth device flow is added later, a `~/.config/valt/tokens.json` with refresh tokens will be split out.

### Environment variable overrides

| Variable | Purpose |
|----------|---------|
| `VALT_API_KEY` | API key (overrides config file) |
| `VALT_BASE_URL` | Server URL (overrides config file, default: `https://valt.example.com`) |

### API key format

`vlt_<key_id>_<secret>` - already implemented. The `vlt_` prefix enables secret scanning in git hooks and GitHub secret scanning.

### Auth growth path

1. **v1 (now):** API key paste in `valt init`. Config file storage.
2. **v2:** OAuth Device Flow for `valt login`. Browser-based auth, receives JWT. API keys still supported for automation/CI.
3. **v3:** Scoped API keys (read-only, write-only, admin) for fine-grained access control.

---

## 7. Sync Protocol (SDK perspective)

### Cursor model

- Server assigns monotonic `change_seq` to every write
- Client tracks cursor (highest `change_seq` seen)
- Pull returns entries where `change_seq > cursor`
- Integer cursor, not opaque (matches current server implementation)

### Push semantics

- Entries are deduplicated by `(producer, source_id)` + `content_hash`
- Same content = skip, different content = update (last-write-wins)
- `idempotency_key` for safe retries of entire batches
- Max 1,000 entries per batch

### Pull semantics

- Cursor-based, ordered by `change_seq ASC`
- `has_more` flag for pagination
- Tombstones (`is_deleted: true`) included so clients observe deletes
- Filters: `producers`, `kinds`

### SDK convenience: `pull_all`

`client.sync.pull_all(cursor=0)` follows pagination automatically, returns all entries and the final cursor. Used for initial sync and full resync.

### Conflict resolution

Last-write-wins at the server. The SDK does not implement client-side conflict detection for v1. The server's `change_seq` ordering is the source of truth. See `docs/bloon-migration.md` for the conflict state machine.

### Retry policy

The SDK does not auto-retry by default. Consuming tools handle retry logic because they know their tolerance for latency and failure. The exception objects provide enough information (`retry_after` on 429, `request_id` on all errors) for callers to implement their own retry.

If demand arises, a `retries=3` parameter on the `Valt` constructor could add exponential backoff with jitter.

---

## 8. bloon Integration Pattern

How bloon will use the Python SDK (details in `docs/bloon-migration.md`):

```python
from valt.client import Valt, Entry

# In bloon's cloud.py
client = Valt.from_config()  # or Valt(api_key=..., base_url=...)

# Push a task
entry = Entry(
    producer="bloon",
    kind="task",
    source_id="bl-42",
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
- Test error mapping: every HTTP status code maps to the right exception
- Test config loading: env vars, file, missing file, malformed file

### Integration tests

- Optional, run against a real Valt server (`VALT_TEST_URL` env var)
- Push/pull round-trip, search, status
- Skipped in CI unless explicitly enabled

### CLI tests

- Existing `test_cli.py` tests updated to mock SDK instead of raw httpx
- Verifies CLI output formatting, `--json` flag, error display

---

## 10. Implementation Plan

1. Create `src/valt/client/` package with `__init__.py`, `core.py`, `models.py`, `exceptions.py`, `config.py`, `cursor.py`
2. Implement `SyncService` and `SearchService` with `_request` error mapping
3. Write SDK unit tests (target: full coverage of happy path + all error codes)
4. Rewire `cli.py` to use `Valt.from_config()` + SDK methods
5. Update existing CLI tests
6. Run full test suite (`pytest`, `ruff`, `mypy`)
7. Update `docs/api-reference.md` with SDK usage examples
8. Commit as single feature branch, external review via `/review-package`

No new dependencies. The SDK uses `httpx` and `pydantic`, both already in `pyproject.toml`.

---

## 11. What This Does NOT Cover

- **Async client:** Deferred. Add `AsyncValt` when a consumer needs it.
- **Auto-retry:** Deferred. Callers handle retry for v1.
- **Webhook/event subscriptions:** Not in scope for sync SDK.
- **Admin/billing SDK methods:** Not needed by tool consumers. Dashboard-only.
- **Code generation:** Not justified for 5 endpoints and a solo maintainer.
- **Offline queue:** bloon implements its own push queue in SQLite. The SDK is online-only.
