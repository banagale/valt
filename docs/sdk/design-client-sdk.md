# Valt Client SDK Design

This document describes the Python client SDK (`valt.client`) as shipped: what it does, the decisions behind it, and what it deliberately leaves to the calling tool. Anything not built is marked **Not implemented**. The code in `src/valt/client/` and the [API reference](../api-reference.md) are authoritative where this document is less precise.

---

## 1. Goals

The SDK lets any command-line tool add Valt sync as a library dependency. It:

1. Works as an importable library, not a wrapper around the CLI.
2. Gives typed models that mirror the API's JSON.
3. Works against any self-hosted server; the server URL is always explicit, with no default.
4. Handles authentication, pagination and error mapping, so consuming tools don't have to.
5. Is the layer the `valt` CLI itself is built on.

---

## 2. Decisions

### Python only

The server and CLI are Python, and so is the SDK. **Not implemented:** SDKs for other languages. If one is added, the shared contract-test idea in [section 9](#9-testing) keeps them in step.

### Hand-written, not generated

The client surface is small: push, pull, status, search and health. Generated clients (from an OpenAPI schema) would add a toolchain for little gain. The server can publish its OpenAPI schema (`ENABLE_DOCS=true`), but the SDK does not depend on it.

### Synchronous

The primary consumers are CLI commands that run synchronously, so the SDK uses `httpx.Client`. **Not implemented:** an async client. Models and exceptions do not depend on the transport, so one could be added alongside.

### The caller owns cursors

The SDK returns `next_cursor` from every pull. The caller persists it for the tenant and filter set, alongside its own state. A small optional helper, `FileCursorStore`, can store those cursors in a JSON file.

### No automatic retries

The SDK makes one attempt per call. The calling tool decides its own tolerance for latency and failure. Exceptions expose `retryable`, `retry_after` on rate limits, and `request_id` when the response includes one. **Not implemented:** built-in retries with backoff.

---

## 3. Package layout and distribution

```
src/valt/
  __init__.py          # __version__
  cli.py               # valt CLI (Click + Rich), built on valt.client
  client/
    __init__.py        # public exports
    core.py            # Valt: construction, health, version check, lifecycle
    services/
      sync.py          # SyncService: push, pull, iter_pull, pull_all, status
      search.py        # SearchService: query
    transport.py       # request(): HTTP call plus status-to-exception mapping
    models.py          # Pydantic models mirroring the API
    exceptions.py      # ValtError hierarchy
    config.py          # config file path, load and atomic save
    cursor.py          # CursorStore protocol, FileCursorStore
  server/              # the server; not imported by the client
```

There is one distribution, `valt-sync`, which provides the `valt` import package. A plain install brings only the client dependencies (httpx, pydantic, click, rich) and gives both the SDK and the `valt` command. The server's dependencies live in the `server` extra, and the client never imports server code. The server itself is supported from a source checkout; see the [deployment guide](../deployment.md).

The package requires Python 3.13 or later.

---

## 4. Client construction

```python
from valt.client import Valt

# Explicit (library use): api_key and base_url are both required
client = Valt(api_key="vlt_...", base_url="https://valt.example.com")

# From the file `valt init` writes
client = Valt.from_config()  # or Valt.from_config("/path/to/config.json")

# From VALT_API_KEY and VALT_BASE_URL (both required)
client = Valt.from_env()

# Environment when VALT_API_KEY is set, otherwise the config file
client = Valt.auto()
```

- The constructor does no implicit lookup. Resolution from the environment or a file happens only through the three class methods.
- A missing or blank `base_url` raises `ValtError` with a message saying how to set one.
- `timeout` defaults to 30 seconds. Redirects are not followed: an API that answers with a redirect is treated as an error.
- Requests carry `Authorization: Bearer <api_key>` and `User-Agent: valt-python/<version>`.
- An `http_client` argument accepts a caller-configured `httpx.Client`. The SDK then uses it as is, without adding the key or base URL, and does not close it. The SDK closes only clients it created.
- `Valt` is a context manager; `close()` releases an SDK-owned client.

`health()` calls the unauthenticated health endpoint. `check_version()` returns the server version, logs a warning when its major version differs from the SDK's, and returns `None` when the server cannot be reached.

---

## 5. Operations

```python
from valt.client import Entry

client.sync.push(
    entries=[Entry(producer="example", kind="note", source_id="pd-1", content="hello")],
    idempotency_key="example-batch-1",
)
page = client.sync.pull(cursor=0, limit=100, producers=["example"], kinds=["note"])
for page in client.sync.iter_pull(cursor=0, batch_size=1000):
    ...
entries, cursor = client.sync.pull_all(cursor=0)
status = client.sync.status()
hits = client.search.query("example", producers=["example"], limit=10)
```

| Method | Endpoint | Returns |
|---|---|---|
| `sync.push(entries, idempotency_key=None)` | `POST /api/v1/sync/push` | `PushResponse` (`created`, `updated`, `skipped`, `deleted`) |
| `sync.pull(cursor=0, limit=100, producers=None, kinds=None)` | `GET /api/v1/sync/pull` | `PullResponse` (`entries`, `next_cursor`, `has_more`) |
| `sync.iter_pull(cursor=0, producers=None, kinds=None, batch_size=1000)` | repeated pulls | iterator of `PullResponse` pages |
| `sync.pull_all(cursor=0, producers=None, kinds=None, batch_size=1000)` | repeated pulls | `(list[SyncEntry], final_cursor)` |
| `sync.status()` | `GET /api/v1/sync/status` | `SyncStatus` |
| `search.query(q, producers=None, kinds=None, limit=50)` | `GET /api/v1/search` | `SearchResponse` (`results`, `total`) |
| `health()` | `GET /api/v1/health` | `HealthResponse` (`status`, `version`) |

`push` accepts `Entry` objects or plain dicts. List filters are sent comma-separated. The server caps `limit` at 1,000 for pulls and 200 for searches; larger values return `422`.

### Models

The models in `valt/client/models.py` mirror the server's response schemas but are defined separately, so the client has no server dependency. `Entry` checks the same field lengths as the server (`producer` and `kind` 1-100 characters, `source_id` 1-255); the server applies the remaining validation and size limits. `SyncEntry` and `SearchHit` carry `id` as a `UUID` and timestamps as `datetime`.

---

## 6. Errors

API calls report failures through the `ValtError` hierarchy. A successful call requires a 2xx response with a body that matches the expected model.

| Condition | Exception | `retryable` |
|---|---|---|
| Transport failure (including a timeout or protocol failure) or an invalid server URL | `ValtConnectionError` | yes |
| 2xx with invalid JSON or a body that fails response validation | `ValtResponseError` | no |
| 401 | `ValtAuthError` | no |
| 403 | `ValtForbiddenError` | no |
| 404 | `ValtNotFoundError` | no |
| 409 | `ValtConflictError` | no |
| 409 with error code `stale_cursor`, `cursor_stale` or `cursor_expired`, or 410 | `ValtStaleCursorError` | no |
| 422 | `ValtValidationError` | no |
| 429 | `ValtRateLimitError`, with `retry_after` in seconds from the `Retry-After` header | yes |
| 5xx | `ValtServerError` | yes |
| Anything else, including 3xx and 413 | `ValtError` | no |

Exceptions provide `status_code` and `request_id` (from `X-Request-ID`) when available. For HTTP errors with a JSON object body, the exception also exposes that object as `body` and reads `error_code` from its `error` or `error_code` field, if present. Other body shapes still use the HTTP status to select the exception. The message formats FastAPI validation errors and identifies HTML responses that suggest a wrong server URL. `iter_pull` raises `ValtError` if the server returns `has_more` without advancing the cursor.

The server returns `409` with `stale_cursor` when the requested cursor is
ahead of the tenant's highest stored change sequence. The SDK raises
`ValtStaleCursorError`. Reconcile pending local changes and rebuild from cursor
0. After a backup restore, replace all saved cursors, including filtered
cursors, even if no exception is raised. See the
[restore procedure](../deployment.md#restore).

---

## 7. Configuration

`valt init` and `save_config()` write `$XDG_CONFIG_HOME/valt/config.json` (default `~/.config/valt/config.json`) atomically with mode `0600`:

```json
{
  "server_url": "https://valt.example.com",
  "api_key": "vlt_..."
}
```

| Variable | Purpose |
|----------|---------|
| `VALT_API_KEY` | API key for `Valt.from_env()` and `valt init` without `--key`. Selects the environment in `Valt.auto()`. |
| `VALT_BASE_URL` | Server URL for `Valt.from_env()` and `valt init` without `--server`. |
| `XDG_CONFIG_HOME` | Base directory for the config file |

The API key is the only credential the SDK uses. Session tokens are for the dashboard and account API and are not part of the SDK. The `vlt_` prefix makes keys easy for secret scanners to recognise.

---

## 8. Sync from a tool's point of view

### Cursor model

Pull is incremental latest-state sync. Each pull returns current rows with `change_seq` above the cursor in ascending order. Several edits to the same `(producer, source_id)` between pulls can appear as a single row with the latest state. A delete is visible as a tombstone while that row is still deleted and matches the pull filters. A resurrection before the next pull can hide the intermediate delete.

Sequence numbers span the tenant, so filtered pulls may have gaps. The caller owns a cursor for each tenant and distinct producer/kind filter set. Continue from that feed's returned `next_cursor` and start at zero for a new or broader filter so earlier matches are included. Filters use the current kind. An entry that changes kind can leave the old filter without a tombstone.

### Pagination

`iter_pull()` is the main primitive: it yields one page at a time, and the caller processes the page and then commits `page.next_cursor`. Committing only after processing means a crash replays a page rather than skipping it.

```python
from valt.client import FileCursorStore

store = FileCursorStore("~/.local/share/example/cursors.json")
for page in client.sync.iter_pull(cursor=store.get("example"), producers=["example"]):
    apply(page.entries)
    store.set(page.next_cursor, "example")
```

`pull_all()` collects every page in memory; use it for small data sets.

### Push

`(producer, source_id)` identifies an entry. A push creates it, updates it when content, kind, metadata or schema version changed, or skips it when nothing changed. A push with `is_deleted=True` writes a tombstone. Whole batches are atomic. An `idempotency_key` makes a retried batch return the original counts instead of applying again; the key is scoped to the API key.

The push response reports counts. The `highest_change_seq` from `sync.status()` describes the tenant as of the status read and can include other writers' commits.

### First sync on a machine

1. **Known-empty remote with no concurrent writer:** push all local data, then seed the pull cursor from `status().highest_change_seq` while you are still the only writer.
2. **Existing or unknown remote, or possible concurrent writes:** pull from cursor 0 and merge the remote entries into local state, then push local-only changes. Continue from the cursor of the last applied pull page so previously unseen rows can still be fetched.

### Conflicts

Pushes are serialized per tenant. The last committed write determines the current state, regardless of request arrival time or client timestamps. The SDK applies no conflict detection.

### Offline work

The SDK is online-only. A tool that must work offline keeps its own queue of pending changes and pushes them later.

---

## 9. Testing

- `tests/test_client.py` covers the SDK with mocked transports: construction and resolution order, config loading and saving, cursor storage, error mapping for every status class (including redirects, unexpected 4xx, HTML bodies, request ID and error code capture, and a non-numeric `Retry-After`), connection failures and timeouts, and `http_client` ownership.
- `tests/test_cli.py` covers the CLI on top of a mocked SDK.
- Server behavior is covered by the server test suite, with the database mocked; maintenance commands also have tests against a real PostgreSQL in CI.

`iter_pull`'s non-advancing cursor guard and the invalid-URL message have no tests yet.

**Not implemented:** end-to-end tests that run the SDK against the real FastAPI app (for example through `httpx.ASGITransport`) to catch drift between the hand-written models and the server's responses, and a shared YAML contract suite for SDKs in other languages.

---

## 10. Out of scope

- Account and API key management: use the dashboard or the account API.
- Session (JWT) authentication.
- Change notifications or subscriptions.
- An async client, built-in retries and a durable offline queue, each **not implemented**.
