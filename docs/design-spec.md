# Valt: Design Specification

This document explains how Valt is built and why. It describes shipped behavior; anything not built yet is marked **Not implemented**. Where it differs from the code, the code and [the API reference](api-reference.md) win.

---

## 1. What is Valt?

Valt is a self-hostable sync server for command-line tools. A tool that keeps data locally (SQLite, JSON, config files) can use Valt to push its records up, pull them down on another machine, and search across them.

The platform is generic. The API does not know or care what kind of data is being synced: every record is an opaque text `content` plus a tool-chosen `producer`, `kind` and `source_id`.

**Deployment model:** self-hosted with Docker Compose, or run from a source checkout. Nothing is metered or billed: there are no plans, quotas or usage counters.

---

## 2. Architecture

### Stack
- Python 3.13+, FastAPI, SQLAlchemy async (asyncpg), PostgreSQL 18
- Alembic for migrations of the shared schema
- Jinja2 + htmx + Bootstrap 5 for the dashboard, served from vendored copies
- PyJWT for session tokens, bcrypt for passwords and API key secrets
- Docker Compose for deployment, uv for package management

### Multi-tenancy
Each account owns one tenant, and each tenant gets a dedicated PostgreSQL schema. New tenants use `t_<tenant uuid hex>`, which always fits PostgreSQL's 63-character identifier limit; tenants created by earlier versions keep their stored `tenant_<slug>` name. This gives hard data isolation without separate databases.

The tenant schema contains a single generic table, **entries**, created at registration together with its sequence, indexes and full-text trigger.

### Entry model (the universal sync unit)
```
entries
  id              TEXT PK (UUID)           -- server-assigned
  change_seq      BIGINT NOT NULL          -- server-assigned monotonic sequence (sync cursor)
  producer        VARCHAR(100) NOT NULL    -- tool namespace
  kind            VARCHAR(100) NOT NULL    -- record type within producer: "task", "config"
  source_id       VARCHAR(255) NOT NULL    -- client-side unique ID for idempotent push
  schema_version  INTEGER DEFAULT 1        -- client content schema version
  content_hash    VARCHAR(64) NOT NULL     -- SHA-256 of content, for change detection
  content         TEXT NOT NULL            -- the data, as text
  metadata        JSONB                    -- tool-specific fields, returned as sent
  version         INTEGER DEFAULT 1        -- incremented on every update
  is_deleted      BOOLEAN DEFAULT FALSE
  created_at      TIMESTAMPTZ
  updated_at      TIMESTAMPTZ
  deleted_at      TIMESTAMPTZ
  search_vector   TSVECTOR                 -- full-text index of content, kept by a trigger
```

**Indexes:**
- `UNIQUE(producer, source_id)`: idempotent push, namespaced per tool
- `INDEX(change_seq)`: sync cursor queries
- `INDEX(producer, kind)`: filtered pulls
- `INDEX(is_deleted, change_seq)`: live and tombstone scans
- GIN index on `search_vector`: full-text search

**Key design decisions:**
- `producer` separates tool namespaces, so two tools that both use `source_id` "42" never collide in one tenant.
- `source_id` is NOT NULL. PostgreSQL allows multiple NULLs in a unique constraint, which would break `UNIQUE(producer, source_id)` and with it idempotent push.
- `change_seq` is a server-assigned monotonic BIGINT. Writes are serialized per tenant (see below), so sequence values become visible in order.
- `schema_version` lets clients declare their content format version. The server stores it and never validates content structure.
- `content` is text. Binary payloads need encoding (for example base64).
- The API stores and returns `metadata` without indexing it or exposing a filter. Push compares metadata with JSONB equality, which distinguishes booleans from numbers inside objects and arrays and treats top-level `null` and `{}` as equivalent.
- A soft delete preserves the stored content and its hash, records the incoming kind, sets `deleted_at`, increments `version`, and advances `change_seq`. A new tombstone starts at version 1 with `deleted_at` set. Repeated deletes leave the row intact. Tombstones (`is_deleted=true`) stay in the change feed so every client can observe deletes. Tombstones are kept until the account is purged.

### Write serialization

PostgreSQL sequences are not commit-ordered: transaction A can take seq 10, transaction B seq 11, and B can commit first. A client that pulled after B would advance its cursor past 10 and never see A's write.

Valt avoids this by taking `pg_advisory_xact_lock(<hash of tenant id>)` at the start of every push transaction, before reading idempotency records or existing entries. Only one push per tenant runs at a time, so sequence assignment follows commit order. The lock is released when the transaction ends. For the target workload (one owner per tenant, a few machines) the cost is negligible. Higher write concurrency would need a commit-ordered change log instead.

### Shared schema (public)

- **users**: email (stored lowercased), hashed_password, is_active, is_verified, token_version
- **tenants**: name, slug, schema_name, owner_id, is_active
- **deleted_tenants**: account deletion requests and their purge status
- **api_keys**: key_id, key_hash (bcrypt), tenant_id, name, last_used_at, is_active
- **sync_idempotency**: (tenant_id, key_id, idempotency_key) with the request hash and stored response, for push replay
- **audit_log**: tenant_id, user_id, action, details. The table exists and account purge clears it; **not implemented:** nothing writes audit events yet.

`is_verified` is always false: **not implemented:** email verification.

---

## 3. API surface

The [API reference](api-reference.md) documents every endpoint, status code and limit. In summary:

| Area | Routes | Credential |
|---|---|---|
| Sync | `POST /api/v1/sync/push`, `GET /api/v1/sync/pull`, `GET /api/v1/sync/status` | API key |
| Search | `GET /api/v1/search` | API key |
| Auth | `POST /api/v1/auth/register`, `POST /api/v1/auth/login` | None |
| API keys | `POST`, `GET /api/v1/auth/api-keys`, `DELETE /api/v1/auth/api-keys/{id}` | Session token |
| Account | `GET`, `PATCH`, `DELETE /api/v1/account`, `GET /api/v1/account/export` | Session token |
| Health | `GET /api/v1/health` | None |

### Sync contract

**Push.** A batch is validated as a whole before anything is written: invalid fields, U+0000 in any decoded string, and batch, content or metadata size violations return `422`; a raw body over its limit returns `413` before JSON parsing; a duplicate `(producer, source_id)` within one batch returns `400`. A valid batch is applied in one transaction. An existing live entry is updated when its content, kind, metadata or schema version differs, and skipped when all match. A soft delete stores the incoming kind and advances `change_seq` so the tombstone reaches the pull feed; a repeated tombstone is skipped; a live push resurrects a tombstone. The response counts `created`, `updated`, `skipped` and `deleted`. An optional `idempotency_key` replays the stored response for an identical retry and returns `409` for a different body.

| Push setting | Default | Measured size |
|--------------|---------|---------------|
| `SYNC_MAX_REQUEST_BYTES` | 10,485,760 (10 MiB) | Raw HTTP body bytes per push |
| `SYNC_MAX_BATCH_SIZE` | 1,000 | Entries per push |
| `SYNC_MAX_CONTENT_BYTES` | 1,048,576 (1 MiB) | UTF-8 bytes of decoded content per entry |
| `SYNC_MAX_METADATA_BYTES` | 65,536 (64 KiB) | UTF-8 bytes of compact JSON metadata per entry, without forced ASCII escaping. Null counts as zero bytes. |

Push bodies are uncompressed JSON. **Not implemented:** gzip request bodies.

**Pull.** Incremental latest-state sync returns the current row for each matching `(producer, source_id)` whose `change_seq` exceeds the cursor, in ascending sequence order. Multiple edits before a pull coalesce into the latest state. A tombstone is visible while it is the current row and matches the filters. If an entry is deleted and resurrected between pulls, the next pull can return only the resurrected row. Filters use the row's current kind, so a kind change appears under the new kind and emits no removal under the old kind.

A pull cursor ahead of the tenant's highest stored `change_seq` returns `409`
with `stale_cursor`, regardless of filters. A database restore requires a full
client reset even if the old cursor is still within range. See the
[restore procedure](deployment.md#restore).

**Cursors.** Each page contains up to 1,000 rows, plus `next_cursor` and `has_more`. An empty page returns the caller's cursor unchanged. The caller keeps a separate cursor for each tenant and distinct producer/kind filter set and advances it only after applying the page. Start at zero when adding or broadening a filter so older rows in the new scope are included. Seed a cursor from status only when local state already covers that scope and no other writer can commit between the initial push and the status read.

**Ordering and conflict resolution.** The tenant lock makes sequence visibility follow transaction commit order. Concurrent pushes may acquire the lock in a different order from request arrival. The last committed write determines an entry's state, independently of client timestamps. Valt applies writes without merging or detecting conflicts.

---

## 4. Dashboard

Server-rendered Jinja2 + htmx + Bootstrap 5 under `/cloud/`, just enough to manage an account. `GET /` redirects to the login page. The pages load only same-origin scripts and styles, with no inline script.

- Login and register (register redirects to login once registration is closed)
- Settings: account email, API key create, list and revoke
- Sync status: live entry counts by producer and kind, highest `change_seq`
- Sign out

**Not implemented:** account editing and deletion in the dashboard (use the API), team management, admin pages, audit log viewer, entry browser, search UI.

---

## 5. CLI and SDK

The `valt` CLI is a thin layer over the Python client SDK (`valt.client`); see the [SDK design](sdk/design-client-sdk.md).

```
valt init [--server URL] [--key KEY]      save and validate the server URL and API key
valt push --file PATH [--json-output]      push entries from a JSON array or JSONL file
valt pull [--producer NAME] [--kind KIND] [--cursor N] [--limit N] [--out PATH] [--json-output]
valt status [--json-output]                live entry counts and highest change_seq
valt search QUERY [--producer NAME] [--kind KIND] [--limit N] [--json-output]
```

`valt init` uses `VALT_BASE_URL` and `VALT_API_KEY` when the corresponding flags are omitted and prompts for missing values. The CLI accepts `--limit` values from 1 to 1000 for pull and from 1 to 200 for search, matching the server.

API keys are created and revoked in the dashboard or through the API. **Not implemented:** a `valt keys` command and login from the CLI without copying a key.

---

## 6. Security

### Authentication
- API keys: `vlt_<key_id (16 hex)>_<secret (24 hex)>`. The key_id gives an indexed lookup; the secret is verified against a bcrypt hash (12 rounds) off the event loop. Keys of a deactivated tenant are refused.
- Session tokens: HS256 JWTs signed with `API_SECRET_KEY`, carrying user, tenant, `token_version` and expiry (default 24 hours, no refresh tokens). Sent as a Bearer header or the `valt_session` cookie (`HttpOnly`, `SameSite=Lax`, `Path=/`, `Secure` unless disabled).
- The server refuses to start when `API_SECRET_KEY` is empty, shorter than 32 characters or a value that once shipped as a placeholder.
- Passwords: 8 to 72 UTF-8 bytes, bcrypt with 12 rounds. Login runs one bcrypt check whether or not the email exists, so timing does not reveal accounts.
- Registration is open until the first account exists, then closed unless `REGISTRATION_ENABLED=true`. A database lock serializes registrations so two first sign-ups cannot both succeed.

### Session security
- CSRF: cookie-authenticated state changes and every dashboard form submission must carry an `Origin` (or `Referer`) equal to the request's own origin or listed in `ALLOWED_ORIGINS`. Bearer-JWT requests are exempt because browsers never add that header on their own.
- Revocation: a password change increments `token_version`, ending every existing session, the caller's included. Account deletion deactivates the user, which also ends them. **Not implemented:** revoking a single session, or a server-side logout.

### Data isolation
- Schema-per-tenant isolation. Tenant queries name the schema explicitly and never rely on `search_path`; schema names are validated before they are interpolated into SQL.
- One owner per tenant; there are no roles.

### API and transport
- Rate limits per client address: register 5/min, login 10/min, push 60/min, pull 120/min, search 30/min. In-memory, per server process.
- Configurable raw-body, batch, content and metadata limits on push.
- CORS limited to `ALLOWED_ORIGINS`.
- Every response carries a strict Content-Security-Policy, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and `Referrer-Policy: strict-origin-when-cross-origin`; `Strict-Transport-Security` when the request arrived over HTTPS.
- Forwarded headers are honoured only from addresses in `TRUSTED_PROXY_IPS` (empty by default).
- The container runs as an unprivileged user with `no-new-privileges`.

### Account lifecycle
- Deletion immediately deactivates the account, its tenants and their API keys, and records the request.
- An operator command purges deactivated tenants past a grace period (default 30 days); another prunes old push idempotency records. The server does not schedule either.
- The account export contains account and tenant metadata only. Clients retrieve synced entries through pull.

### Known gaps
**Not implemented:** password reset (an operator resets a password in the database), email verification, multi-factor authentication, scoped or read-only API keys, encryption at rest beyond what the database volume provides.

---

## 7. Deployment and operations

The [deployment guide](deployment.md) is the operator reference. Design points:

- Docker Compose runs the API and PostgreSQL. The entrypoint runs `alembic upgrade head`, then uvicorn on port 8443 (plain HTTP). TLS terminates at a reverse proxy or Tailscale Serve.
- The server is supported from a source checkout; the published wheel carries the client and CLI but not the migrations.
- All state is in PostgreSQL; backups are `pg_dump` logical dumps.
- Migrations manage the shared schema. A migration that changes tenant tables loops over every registered tenant schema inside the same transaction, validating each name first, so it applies to all tenants or none.
- Every migration defines a downgrade. Downgrades of migrations that drop data restore structure only, and the email-lowercasing downgrade leaves addresses lowercased.
- CI runs the tests, lint and formatting, and a migration smoke test against a real PostgreSQL that upgrades, downgrades and runs `alembic check`.
- Logs are plain text on stdout. Sentry is optional and needs `sentry-sdk` installed separately.
- **Not implemented:** a database check in the health endpoint, structured JSON logging, Sentry release tagging, tombstone purge.

---

## 8. Design decisions

1. **Content format.** Text only. Binary payloads need encoding.
2. **Conflict resolution.** The last committed write determines the entry's state.
3. **Multi-tool tenants.** One account, one tenant, many tools. `producer` namespaces entries, and `UNIQUE(producer, source_id)` applies per tenant schema.
4. **Sync cursor.** The server-assigned `change_seq`, not timestamps, which avoids clock skew and duplicate-timestamp problems.
5. **Tombstones.** Kept in the change feed so clients that were offline can still observe deletes.
6. **Content schema evolution.** Clients declare `schema_version` and handle compatibility themselves; the server stores it and does not inspect content.
7. **One distribution.** The `valt-sync` distribution (import package `valt`) holds the client SDK, the CLI and the server code. The client installs with only its own dependencies; the server's live in the `server` extra.

## 9. Open questions

1. Should the platform offer change notifications (webhooks or long polling) so clients need not poll?
2. Should there be a bulk import path for a large first sync?
3. At what tenant count does schema-per-tenant need reconsidering?
4. Should tombstones expire, and how should a client that falls behind the window learn it must resync?

---

## 10. Source layout

The directory overview in [AGENTS.md](../AGENTS.md#repository-layout) is the maintained map of the code.
