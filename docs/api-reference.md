# Valt API Reference

Base URL: your self-hosted server, e.g. `https://valt.example.com`

All API endpoints are under `/api/v1/`. Requests and responses are JSON. `GET /` redirects to the dashboard login at `/cloud/login`. With `ENABLE_DOCS=true` the server also serves the generated OpenAPI schema at `/openapi.json` and interactive docs at `/docs` and `/redoc`; they are off by default.

Every response carries an `X-Request-ID` header with the value the client sent or a new UUID. Quote it when reporting a problem. SDK errors carry the response header as `request_id` when available.

---

## Authentication

Valt accepts two kinds of credential. Each route takes exactly one kind.

| Credential | Routes | How to send it |
|---|---|---|
| API key | `/api/v1/sync/*`, `/api/v1/search` | `Authorization: Bearer vlt_<key_id>_<secret>` |
| Session token (JWT) | `/api/v1/auth/api-keys*`, `/api/v1/account*` | `Authorization: Bearer <jwt>`, or the `valt_session` cookie |
| None | `/api/v1/health`, `/api/v1/auth/register`, `/api/v1/auth/login` | |

A session token does not work on the sync and search routes, and an API key does not work on the session routes.

### API key (tools and the CLI)

API keys authenticate sync and search requests:

```
Authorization: Bearer vlt_<key_id>_<secret>
```

Key format: `vlt_` prefix, 16-hex key ID, underscore, 24-hex secret. Example:

```
Authorization: Bearer vlt_a1b2c3d4e5f60708_9a8b7c6d5e4f3a2b1c0d9e8f
```

Create keys in the dashboard at `/cloud/settings` or with [`POST /api/v1/auth/api-keys`](#post-apiv1authapi-keys). A key works until it is revoked or its account is deleted. A missing header, a malformed key, or a revoked, unknown or deactivated key returns `401`.

### Session token (JWT Bearer or cookie)

[Register](#post-apiv1authregister) and [login](#post-apiv1authlogin) return a session token in the response body and also set it as the `valt_session` cookie. Send the token from the body as a Bearer header from scripts and other non-browser clients:

```bash
TOKEN=$(curl -fsS https://valt.example.com/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email": "user@example.com", "password": "example-password"}' | jq -r .access_token)
curl -fsS https://valt.example.com/api/v1/account -H "Authorization: Bearer $TOKEN"
```

- **Token.** An HS256 JWT signed with the server's `API_SECRET_KEY`, carrying the user ID (`sub`), `tenant_id`, `token_version` and `exp`. Every claim is required.
- **Lifetime.** `JWT_TOKEN_EXPIRE_HOURS` (default 24 hours). There are no refresh tokens: log in again when the token expires.
- **Cookie.** `valt_session`, `HttpOnly`, `SameSite=Lax`, `Path=/`, `Max-Age` equal to the token lifetime, and `Secure` unless `SESSION_COOKIE_SECURE=false`.
- **Which one is used.** A Bearer header that does not start with `vlt_` takes precedence: the cookie is then ignored, and an invalid Bearer token returns `401` rather than falling back to the cookie. Without such a header the cookie is used. With neither, the request gets `401 Not authenticated`.
- **Refused tokens.** A token with a bad signature, an expired or missing claim, an inactive or deleted user or tenant, or an old `token_version` returns `401`.
- **Revocation.** Changing the account password increments the user's `token_version`, which ends every existing session, the caller's included. Deleting the account ends them too. There is no logout endpoint in the API; the dashboard's sign-out only clears the browser cookie, so a token copied out of a response stays valid until it expires or the password changes.

### Cross-site request protection (CSRF)

A browser attaches the session cookie to requests that other sites trigger, so every state-changing request authenticated by the cookie must prove it comes from a trusted page. The rule:

1. Valt takes the request's `Origin` header. Without one, it takes the scheme and host of the `Referer` header.
2. That origin must equal the request's own origin (scheme, host and port as Valt received them) or exactly match an entry in `ALLOWED_ORIGINS`.
3. Otherwise the request fails with `403 CSRF validation failed`. A request with neither header also fails.

Which requests are checked:

| Requests | Checked |
|---|---|
| `POST /api/v1/auth/api-keys`, `DELETE /api/v1/auth/api-keys/{id}`, `PATCH /api/v1/account`, `DELETE /api/v1/account` authenticated by the cookie | Yes |
| The same routes authenticated by a Bearer JWT | No: browsers never add that header on their own, so a cross-site page cannot make a request carry it |
| Every dashboard form submission: `POST /cloud/login`, `POST /cloud/register`, `POST /cloud/logout`, `POST /cloud/settings/api-keys`, `DELETE /cloud/settings/api-keys/{id}` | Always, signed in or not |
| `GET` requests and API-key routes | No |

Behind a reverse proxy that terminates TLS, Valt receives plain `http` unless the proxy is listed in `TRUSTED_PROXY_IPS`, so the public `https://` origin must be listed in `ALLOWED_ORIGINS` (see [Proxy trust](deployment.md#4-proxy-trust-trusted_proxy_ips)). CLI and SDK clients use API keys and are not affected.

`ALLOWED_ORIGINS` is also the CORS allowlist, with credentials allowed, so list only origins that serve Valt.

---

## Health

### GET /api/v1/health

Report that the API process is up, and its version. No authentication required. It does not check the database.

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
  "password": "example-password"
}
```

**Response 201**
```json
{
  "access_token": "<jwt_token>",
  "token_type": "bearer"
}
```

Passwords must be 8 to 72 bytes (UTF-8). The new account gets its own tenant, and the response signs it in: the body carries a [session token](#session-token-jwt-bearer-or-cookie) and the `valt_session` cookie is set.

**Status codes**
- `201` Created
- `403` Registration closed (an account exists and `REGISTRATION_ENABLED` is not `true`)
- `409` Email already registered
- `422` Invalid email address or password length
- `429` [Rate limit](#rate-limits) exceeded

---

### POST /api/v1/auth/login

Authenticate and get a [session token](#session-token-jwt-bearer-or-cookie). The email is matched case-insensitively.

**Request body**
```json
{
  "email": "user@example.com",
  "password": "example-password"
}
```

**Response 200**
```json
{
  "access_token": "<jwt_token>",
  "token_type": "bearer"
}
```

Also sets the `valt_session` cookie.

**Status codes**
- `200` OK
- `401` Invalid credentials
- `403` Account deactivated
- `422` Malformed body or email address
- `429` [Rate limit](#rate-limits) exceeded

---

### POST /api/v1/auth/api-keys

Create a new API key. Requires a session token; a cookie-authenticated request must pass the [CSRF check](#cross-site-request-protection-csrf).

**Request body**
```json
{
  "name": "laptop"
}
```

**Response 201**
```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "key_id": "a1b2c3d4e5f60708",
  "name": "laptop",
  "created_at": "2026-04-01T12:00:00Z",
  "last_used_at": null,
  "full_key": "vlt_a1b2c3d4e5f60708_9a8b7c6d5e4f3a2b1c0d9e8f"
}
```

`name` is 1 to 255 characters. The `full_key` is only returned once, and the response carries `Cache-Control: no-store`. Store it securely.

**Status codes**
- `201` Created
- `401` Not authenticated
- `403` CSRF validation failed (cookie sessions only)
- `422` Missing or invalid `name`

---

### GET /api/v1/auth/api-keys

List all active API keys for your account. Requires a session token.

**Response 200**
```json
[
  {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "key_id": "a1b2c3d4e5f60708",
    "name": "laptop",
    "created_at": "2026-04-01T12:00:00Z",
    "last_used_at": "2026-04-02T09:15:00Z"
  }
]
```

The secret portion of the key is never returned after creation.

**Status codes**
- `200` OK
- `401` Not authenticated

---

### DELETE /api/v1/auth/api-keys/{id}

Revoke an API key. Requires a session token; a cookie-authenticated request must pass the [CSRF check](#cross-site-request-protection-csrf). Requests that use the key afterwards get `401`.

**Path parameter:** `id` is the key UUID (from the list response), not the `key_id`.

**Response 204** No content.

**Status codes**
- `204` Revoked
- `401` Not authenticated
- `403` CSRF validation failed (cookie sessions only)
- `404` Key not found in your account
- `422` `id` is not a UUID

---

## Sync

All sync endpoints require an [API key](#api-key-tools-and-the-cli).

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

Supply an optional idempotency key using the `Idempotency-Key` header or the `idempotency_key` body field. Keys must be 1–255 characters. If both are supplied, their values must match. Keys are scoped to the API key that sent them. Repeating a push with the same key and entries returns the original response without applying it again. Reusing the key with different entries returns `409`. An empty batch returns zero counts and records the result when a key is supplied.

Operators can [prune old idempotency records](deployment.md#account-deletion-and-maintenance). The prune command defaults to 30 days of retention. After a record is pruned, reusing its key processes a new push without replaying the prior response or rejecting a different body based on the previous use.

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `producer` | string, 1-100 characters | Yes | Tool namespace (e.g. `example`) |
| `kind` | string, 1-100 characters | Yes | Record type within producer (e.g. `task`, `config`) |
| `source_id` | string, 1-255 characters | Yes | Client-assigned unique ID for this record |
| `content` | string | Yes | Content stored as text, subject to the per-entry UTF-8 byte limit. Serialize structured data yourself (for example as JSON text). |
| `metadata` | object | No | Tool-specific JSON object, stored as JSONB and returned as sent. The API has no metadata filter. An empty object is stored and returned as `null`. |
| `schema_version` | integer | No | Client content schema version (default: 1) |
| `is_deleted` | boolean | No | Send `true` to soft-delete the entry |

The decoded strings in `producer`, `kind`, `source_id`, `content`, the idempotency key, and metadata keys and values at any depth must be free of U+0000. Literal backslash text such as `\u0000` is allowed.

**Entry identity.** An entry is identified by `(producer, source_id)`. A live push is skipped when its content, `metadata`, `schema_version`, and `kind` match the stored live row. Metadata uses JSONB equality at every depth. Booleans and numbers are distinct, and top-level `null` and `{}` are equivalent. A change to any of those fields or a resurrection updates the row, increments its version, and advances its change sequence. The first soft delete stores the incoming kind and preserves the stored content and its hash. It sets `deleted_at`, increments the version, and advances the change sequence. A repeated tombstone is skipped. A tombstone for a new identity is stored with `deleted_at` set and counted in `deleted`.

Pushes for one account are applied one at a time, so `change_seq` values become visible in order. The push response does not return a cursor; call `GET /api/v1/sync/status` for the current `highest_change_seq`.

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
- `401` Missing, malformed or revoked API key
- `409` Idempotency key reused with different entries
- `413` Raw push body exceeds `SYNC_MAX_REQUEST_BYTES`
- `422` Invalid body (including U+0000, too many entries, or content or metadata over its limit) or invalid idempotency key. Entry errors include the field and zero-based entry index in `detail[].loc`. Push validation errors omit the submitted values.
- `429` [Rate limit](#rate-limits) exceeded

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
GET /api/v1/sync/pull?cursor=0&producers=example&kinds=task&limit=100
```

**Response 200**
```json
{
  "entries": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "change_seq": 42,
      "producer": "example",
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

Store `next_cursor` locally and use it on the next pull. If `has_more` is `true`, pull again immediately with the returned cursor. On a successful empty page, `next_cursor` equals the cursor you sent. The cursor is account-wide, so it has gaps when you filter; always continue from the returned `next_cursor`.

A cursor above the account's highest stored `change_seq` returns `409` with
`{"error": "stale_cursor", "detail": "Cursor is ahead of the server"}`. The
check covers the entire account, regardless of filters. After restoring a
backup, follow the [client reset procedure](deployment.md#restore) even if
the server accepts the old cursor.

Tombstones (`is_deleted: true`) are included so your client can observe deletes. The server does not purge tombstones, so a client that has been offline for a long time can still resume from its saved cursor.

**Status codes**
- `200` OK
- `401` Missing, malformed or revoked API key
- `409` `stale_cursor`: the cursor is ahead of the account's highest stored change sequence
- `422` `cursor` below 0 or `limit` outside 1-1000
- `429` [Rate limit](#rate-limits) exceeded

---

### GET /api/v1/sync/status

Get aggregate sync statistics for your account. Counts cover live entries only; `highest_change_seq` covers tombstones too.

**Response 200**
```json
{
  "total_entries": 150,
  "entries_by_producer": {
    "example": 150
  },
  "entries_by_kind": {
    "task": 120,
    "config": 30
  },
  "highest_change_seq": 203
}
```

**Status codes**
- `200` OK
- `401` Missing, malformed or revoked API key

---

## Search

### GET /api/v1/search

Full-text search across your live (non-deleted) entries using PostgreSQL full-text search with the `english` configuration, ranked by relevance. Requires an [API key](#api-key-tools-and-the-cli). Only `content` is searched. Every word in `q` must match after stemming; quotes, `OR` and `-term` have no special meaning, and stopwords are ignored.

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
      "producer": "example",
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

`headline` contains the matching passage with search terms highlighted in `<b>` tags. The content is not HTML-escaped, so escape `headline` before rendering it as HTML. `total` counts every match, not only the returned page.

**Status codes**
- `200` OK
- `401` Missing, malformed or revoked API key
- `422` Missing or empty `q`, or `limit` outside 1-200
- `429` [Rate limit](#rate-limits) exceeded

---

## Account

All account endpoints require a [session token](#session-token-jwt-bearer-or-cookie); an API key is refused with `401`. `PATCH` and `DELETE` authenticated by the cookie must pass the [CSRF check](#cross-site-request-protection-csrf).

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
  "password": "new-example-password",
  "current_password": "old-example-password"
}
```

Both `email` and `password` are optional. Include only the fields you want to change. The email is stored lowercased. A new password must be 8 to 72 bytes (UTF-8). A password change ends every session, this one included; no new token is returned, so log in again. API keys are not affected.

**Response 200** Same as GET /api/v1/account.

**Status codes**
- `200` Updated
- `401` Not authenticated
- `403` Current password incorrect, or CSRF validation failed
- `409` Email already in use
- `422` Missing `current_password`, invalid email, or new password length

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

**Status codes**
- `200` Deactivated
- `401` Not authenticated
- `403` CSRF validation failed (cookie sessions only)

---

### GET /api/v1/account/export

Return account and tenant metadata as JSON. This is not a full data export. The response contains the account ID, email, active and verified flags, account creation time, tenant name and slug, and export time. Credentials and synced entries are excluded. To retrieve synced entries before deactivation, use `GET /api/v1/sync/pull` starting at `cursor=0` and follow the returned cursors.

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

Errors from API endpoints return JSON with a `detail` field. Rejected CORS preflights return
HTTP `400` with a plain-text body and the `X-Request-ID` header. An unexpected
API failure returns HTTP `500` with `{"detail": "Internal Server Error"}`.
Dashboard errors can use a browser response with the same `X-Request-ID` header.

```json
{
  "detail": "Email already registered"
}
```

For validation errors (422), `detail` is a list with one item per problem. `loc` names the field, `msg` describes the problem and `type` classifies it. Most routes also include the offending `input` and a `ctx` object; push validation errors leave the submitted values out.

```json
{
  "detail": [
    {
      "type": "value_error",
      "loc": ["body", "email"],
      "msg": "value is not a valid email address: An email address must have an @-sign.",
      "input": "not-an-email",
      "ctx": {"reason": "An email address must have an @-sign."}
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

Limits are token buckets per client address and endpoint group, held in the server process's memory, so they reset when the server restarts. Each group allows a burst of its per-minute count. The API register and login limits count every method; the dashboard limits count only form submissions. Exceeding a limit returns `429 Too Many Requests` with a `Retry-After` header in seconds. Other routes are not rate limited.

Behind a reverse proxy every client shares the proxy's address unless the proxy is listed in `TRUSTED_PROXY_IPS`, in which case Valt uses the client address from `X-Forwarded-For` (see [Proxy trust](deployment.md#4-proxy-trust-trusted_proxy_ips)).
