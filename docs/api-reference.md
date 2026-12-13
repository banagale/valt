# Valt API Reference

Base URL: your self-hosted server, e.g. `https://valt.example.com`

All API endpoints are under `/api/v1/`.

---

## Authentication

Valt has two authentication methods:

### API Key (for CLI and tool integrations)

API keys authenticate sync and search requests. Include the key in the `Authorization` header:

```
Authorization: Bearer vlt_<key_id>_<secret>
```

Key format: `vlt_` prefix, 16-hex key ID, underscore, 24-hex secret. Example:

```
Authorization: Bearer vlt_a1b2c3d4e5f60708_9a8b7c6d5e4f3a2b1c0d
```

Generate keys in the dashboard at `/cloud/settings` or via the API.

### JWT Cookie (for dashboard and account management)

Dashboard sessions use an httponly cookie set on login. For API calls that require JWT auth, the token is also returned in the login response body and can be sent as a Bearer token:

```
Authorization: Bearer <jwt_token>
```

JWT tokens expire after 24 hours by default (configurable via `JWT_TOKEN_EXPIRE_HOURS`). Changing the account password ends every existing session, including the one that made the change; log in again for a new token.

**Same-origin check.** API-key creation and revocation and account update and deletion change state. When such a request is authenticated by the session cookie, it must carry an `Origin` (or `Referer`) that is the server's own origin or is listed in `ALLOWED_ORIGINS`; otherwise it gets `403 CSRF validation failed`. A request authenticated by a Bearer JWT is not checked, because browsers never attach that header on their own. An invalid Bearer token is refused with `401`; it does not fall back to the cookie. An API key (`vlt_...`) is not a session and cannot call these routes.

---

## Health

### GET /api/v1/health

Check server health. No authentication required.

**Response 200**
```json
{
  "status": "ok",
  "version": "0.1.0"
}
```

---

## Auth

### POST /api/v1/auth/register

Create a new account. Registration is open until the first account exists; after that it needs `REGISTRATION_ENABLED=true` on the server.

The email is validated and stored with the whole address lowercased, so an address that differs only by letter case is a duplicate.

**Request body**
```json
{
  "email": "user@example.com",
  "password": "mysecretpassword"
}
```

**Response 201**
```json
{
  "access_token": "<jwt_token>",
  "token_type": "bearer"
}
```

Passwords must be 8 to 72 bytes (UTF-8); anything else returns `422`.

Also sets an httponly session cookie.

**Status codes**
- `201` Created
- `403` Registration closed (an account exists and `REGISTRATION_ENABLED` is not `true`)
- `409` Email already registered

---

### POST /api/v1/auth/login

Authenticate and get a JWT.

**Request body**
```json
{
  "email": "user@example.com",
  "password": "mysecretpassword"
}
```

**Response 200**
```json
{
  "access_token": "<jwt_token>",
  "token_type": "bearer"
}
```

Also sets an httponly session cookie.

**Status codes**
- `200` OK
- `401` Invalid credentials
- `403` Account deactivated

---

### POST /api/v1/auth/api-keys

Create a new API key. Requires JWT auth.

**Request body**
```json
{
  "name": "MacBook Pro"
}
```

**Response 201**
```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "key_id": "a1b2c3d4e5f60708",
  "name": "MacBook Pro",
  "created_at": "2026-04-01T12:00:00Z",
  "last_used_at": null,
  "full_key": "vlt_a1b2c3d4e5f60708_9a8b7c6d5e4f3a2b1c0d"
}
```

The `full_key` is only returned once at creation time. Store it securely.

**Status codes**
- `201` Created
- `401` Not authenticated
- `403` CSRF validation failed (cookie sessions only)

---

### GET /api/v1/auth/api-keys

List all active API keys for your account. Requires JWT auth.

**Response 200**
```json
[
  {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "key_id": "a1b2c3d4e5f60708",
    "name": "MacBook Pro",
    "created_at": "2026-04-01T12:00:00Z",
    "last_used_at": "2026-04-02T09:15:00Z"
  }
]
```

The secret portion of the key is never returned after creation.

---

### DELETE /api/v1/auth/api-keys/{id}

Revoke an API key. Requires JWT auth.

**Path parameter:** `id` is the key UUID (from the list response).

**Response 204** No content.

**Status codes**
- `204` Revoked
- `404` Key not found

---

## Sync

All sync endpoints require API key authentication.

### POST /api/v1/sync/push

Push a batch of entries. The entire batch is applied atomically.

**Limits**

All limits are inclusive and configurable with positive integers on the server.

| Setting | Default | Measured size |
|---------|---------|---------------|
| `SYNC_MAX_REQUEST_BYTES` | 10,485,760 (10 MiB) | Raw HTTP body bytes, including the JSON envelope and escaping |
| `SYNC_MAX_BATCH_SIZE` | 1,000 | Entries per push |
| `SYNC_MAX_CONTENT_BYTES` | 1,048,576 (1 MiB) | UTF-8 bytes of the decoded content string per entry |
| `SYNC_MAX_METADATA_BYTES` | 65,536 (64 KiB) | UTF-8 bytes of compact JSON metadata per entry, with no extra whitespace or forced ASCII escaping. Null counts as zero bytes. |

Use uncompressed JSON. The request limit applies before JSON parsing, including when the push body is streamed without a declared size.

**Request body**
```json
{
  "entries": [
    {
      "producer": "example",
      "kind": "task",
      "source_id": "pd-42",
      "content": "{\"title\": \"Buy groceries\", \"done\": false}",
      "metadata": {"priority": "high"},
      "schema_version": 1,
      "is_deleted": false
    }
  ],
  "idempotency_key": "push-2026-04-01-0001"
}
```

`idempotency_key` (optional, max 255 characters) makes retries safe across requests: repeating a push with the same key and the same body returns the original response without applying it again; the same key with a different body returns `409`.

Operators can [prune old idempotency records](deployment.md#account-deletion-and-maintenance). The prune command defaults to 30 days of retention. After a record is pruned, reusing its key processes a new push without replaying the prior response or rejecting a different body based on the previous use.

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `producer` | string | Yes | Tool namespace (e.g. `bloon`, `contextify`) |
| `kind` | string | Yes | Record type within producer (e.g. `task`, `config`) |
| `source_id` | string | Yes | Client-assigned unique ID for this record |
| `content` | string | Yes | Content stored as text, subject to the per-entry UTF-8 byte limit |
| `metadata` | object | No | Tool-specific filterable fields (JSONB) |
| `schema_version` | integer | No | Client content schema version (default: 1) |
| `is_deleted` | boolean | No | Send `true` to soft-delete the entry |

The decoded strings in `producer`, `kind`, `source_id`, `content`, `idempotency_key`, and metadata keys and values at any depth must be free of U+0000. Literal backslash text such as `\u0000` is allowed.

**Entry identity.** An entry is identified by `(producer, source_id)`. A live push is skipped when its content, `metadata`, `schema_version`, and `kind` match the stored live row. A change to any of those fields or a resurrection updates the row, increments its version, and advances its change sequence. A soft delete stores the incoming kind. A repeated tombstone is skipped.

**Response 200**
```json
{
  "created": 3,
  "updated": 1,
  "skipped": 2,
  "deleted": 0
}
```

**Status codes**
- `200` OK
- `400` Duplicate `(producer, source_id)` pair in the batch
- `401` Invalid API key
- `409` `idempotency_key` reused with a different request body
- `413` Raw push body exceeds `SYNC_MAX_REQUEST_BYTES`
- `422` Invalid body, including U+0000, too many entries, or content or metadata over its limit. Entry errors include the field and zero-based entry index in `detail[].loc`.

---

### GET /api/v1/sync/pull

Pull entries using a cursor (change sequence number). Returns entries ordered by `change_seq` ascending.

A kind change moves the entry into its new `kinds` filter. Pulling only the old kind does not return that change.

**Query parameters**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `cursor` | integer | `0` | Pull entries with `change_seq > cursor` |
| `producers` | string | | Comma-separated producer filter |
| `kinds` | string | | Comma-separated kind filter |
| `limit` | integer | `100` | Max entries to return (1-1000) |

**Example**
```
GET /api/v1/sync/pull?cursor=0&producers=bloon&kinds=task&limit=100
```

**Response 200**
```json
{
  "entries": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "change_seq": 42,
      "producer": "bloon",
      "kind": "task",
      "source_id": "pd-42",
      "content": "{\"title\": \"Buy groceries\", \"done\": false}",
      "metadata": {"priority": "high"},
      "schema_version": 1,
      "version": 1,
      "is_deleted": false,
      "created_at": "2026-04-01T12:00:00Z",
      "updated_at": "2026-04-01T12:00:00Z"
    }
  ],
  "next_cursor": 42,
  "has_more": false
}
```

Store `next_cursor` locally and use it on the next pull. If `has_more` is `true`, pull again immediately with the returned cursor. If no entries are returned, `next_cursor` equals the cursor you sent.

Tombstones (`is_deleted: true`) are included so your client can observe deletes. The server does not purge tombstones, so a client that has been offline for a long time can still resume from its saved cursor.

---

### GET /api/v1/sync/status

Get aggregate sync statistics for your account.

**Response 200**
```json
{
  "total_entries": 150,
  "entries_by_producer": {
    "bloon": 150
  },
  "entries_by_kind": {
    "task": 120,
    "config": 30
  },
  "highest_change_seq": 203
}
```

---

## Search

### GET /api/v1/search

Full-text search across all your entries using PostgreSQL FTS. Requires API key auth.

**Query parameters**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `q` | string | (required) | Search query |
| `producers` | string | | Comma-separated producer filter |
| `kinds` | string | | Comma-separated kind filter |
| `limit` | integer | `50` | Max results (1-200) |

**Example**
```
GET /api/v1/search?q=groceries&kinds=task&limit=10
```

**Response 200**
```json
{
  "results": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "producer": "bloon",
      "kind": "task",
      "source_id": "pd-42",
      "content": "{\"title\": \"Buy groceries\", \"done\": false}",
      "metadata": {"priority": "high"},
      "headline": "Buy <b>groceries</b>, pick up milk"
    }
  ],
  "total": 1
}
```

`headline` contains the matching passage with search terms highlighted in `<b>` tags.

**Status codes**
- `200` OK
- `401` Invalid API key
- `422` Missing `q` parameter

---

## Account

All account endpoints require JWT auth.

### GET /api/v1/account

Get your account profile and tenant info.

**Response 200**
```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "email": "user@example.com",
  "is_active": true,
  "is_verified": false,
  "created_at": "2026-03-01T10:00:00Z",
  "tenant": {
    "name": "user",
    "slug": "user-abc12345"
  }
}
```

---

### PATCH /api/v1/account

Update your email or password. Always requires `current_password` for verification.

**Request body**
```json
{
  "email": "new@example.com",
  "password": "newpassword123",
  "current_password": "oldpassword"
}
```

Both `email` and `password` are optional. Include only the fields you want to change. The email is stored lowercased. A password change ends every session, this one included; no new token is returned.

**Response 200** Same as GET /api/v1/account.

**Status codes**
- `200` Updated
- `403` Current password incorrect
- `409` Email already in use

---

### DELETE /api/v1/account

Deactivate the user, every tenant they own, and all API keys for those tenants in one transaction. Existing sessions and keys then receive `401`, and login returns `403` while the account is deactivated. The email address stays reserved until the operator purges the account.

The data remains in the database until an operator runs [`purge-deleted`](deployment.md#account-deletion-and-maintenance) after the grace period. The command defaults to 30 days from the deletion request.

**Response 200**
```json
{
  "message": "Account deactivated. Its data is permanently deleted after the operator's grace period."
}
```

---

### GET /api/v1/account/export

Return account and tenant metadata as JSON. The response contains the account ID, email, active and verified flags, account creation time, tenant name and slug, and export time. Credentials and synced entries are excluded. To retrieve synced entries before deactivation, use `GET /api/v1/sync/pull` starting at `cursor=0` and follow the returned cursors.

**Response 200**
```json
{
  "account": {
    "id": "...",
    "email": "user@example.com",
    "is_active": true,
    "is_verified": false,
    "created_at": "2026-03-01T10:00:00Z",
    "tenant": {
      "name": "user",
      "slug": "user-abc12345"
    }
  },
  "exported_at": "2026-04-02T12:00:00Z"
}
```

---

## Error Format

All errors return JSON with a `detail` field:

```json
{
  "detail": "Email already registered"
}
```

For validation errors (422), the response lists each field:

```json
{
  "detail": [
    {
      "loc": ["body", "email"],
      "msg": "value is not a valid email address",
      "type": "value_error.email"
    }
  ]
}
```

## Rate Limits

| Endpoint group | Limit |
|----------------|-------|
| Register (`/api/v1/auth/register`, `POST /cloud/register`) | 5 requests/min |
| Login (`/api/v1/auth/login`, `POST /cloud/login`) | 10 requests/min |
| Sync push | 60 requests/min |
| Sync pull | 120 requests/min |
| Search | 30 requests/min |

Limits are per client IP and endpoint group. Exceeding one returns `429 Too Many Requests` with a `Retry-After` header. Behind a reverse proxy every client shares the proxy's IP unless the proxy passes the real address through to uvicorn.
