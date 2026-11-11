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

JWT tokens expire after 24 hours by default (configurable via `JWT_TOKEN_EXPIRE_HOURS`).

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

Create a new account. Requires `ENABLE_REGISTRATION=true` on the server.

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
- `403` Registration disabled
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
- `403` CSRF validation failed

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
- Max 1,000 entries per batch
- Max 1 MB per entry content
- The server enforces no total request-body cap and does not accept compressed bodies; set a body-size limit on your reverse proxy.

**Request body**
```json
{
  "entries": [
    {
      "producer": "bloon",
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

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `producer` | string | Yes | Tool namespace (e.g. `bloon`, `contextify`) |
| `kind` | string | Yes | Record type within producer (e.g. `task`, `config`) |
| `source_id` | string | Yes | Client-assigned unique ID for this record |
| `content` | string | Yes | JSON-serializable content (TEXT, max 1 MB) |
| `metadata` | object | No | Tool-specific filterable fields (JSONB) |
| `schema_version` | integer | No | Client content schema version (default: 1) |
| `is_deleted` | boolean | No | Send `true` to soft-delete the entry |

**Idempotency:** If `(producer, source_id)` already exists and its content, `metadata` and `schema_version` all match the stored row, the entry is skipped. If any of them differs, or the stored row is a tombstone and the pushed entry is live, the entry is updated (last-write-wins). Retrying a batch is safe.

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
- `400` Validation error (batch too large, missing fields, duplicate source_id in batch)
- `401` Invalid API key
- `402` Plan limit exceeded
- `409` `idempotency_key` reused with a different request body
- `422` Malformed body (wrong types, over-length fields)

**402 example**
```json
{
  "error": "plan_limit_exceeded",
  "limit": "entries",
  "current": 1000,
  "max": 1000
}
```

---

### GET /api/v1/sync/pull

Pull entries using a cursor (change sequence number). Returns entries ordered by `change_seq` ascending.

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

Tombstones (`is_deleted: true`) are included so your client can observe deletes. The server does not purge tombstones yet (the plan's `tombstone_retention_days` is not enforced), so a client that has been offline for a long time can still resume from its saved cursor.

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
  "highest_change_seq": 203,
  "devices": [
    {
      "device_id": "mac-mini-home",
      "name": "home server",
      "last_seen_at": "2026-04-02T09:00:00Z",
      "created_at": "2026-03-01T10:00:00Z"
    }
  ]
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
    "slug": "user-abc12345",
    "plan": "free"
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

Both `email` and `password` are optional. Include only the fields you want to change.

**Response 200** Same as GET /api/v1/account.

**Status codes**
- `200` Updated
- `403` Current password incorrect
- `409` Email already in use

---

### DELETE /api/v1/account

Request account deletion. The server records the request with a purge date 30 days out, but no purge job exists yet: the account, its API keys and its data stay active until the operator removes them.

**Response 200**
```json
{
  "message": "Account scheduled for deletion"
}
```

---

### GET /api/v1/account/export

Account data export. Returns your account info and tenant metadata only; it does not include entries (use `GET /api/v1/sync/pull` with `cursor=0` for those), API keys or devices.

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
      "slug": "user-abc12345",
      "plan": "free"
    }
  },
  "exported_at": "2026-04-02T12:00:00Z"
}
```

---

## Billing

All billing endpoints require JWT auth. Billing works only when the operator configures Stripe (`STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRO_PRICE_ID`); otherwise these endpoints return `503`.

### POST /api/v1/billing/checkout

Create a Stripe Checkout session to upgrade to Pro.

**Response 200**
```json
{
  "checkout_url": "https://checkout.stripe.com/pay/cs_..."
}
```

Redirect your user to `checkout_url` to complete payment.

**Status codes**
- `200` OK
- `400` Already on Pro plan
- `503` Billing not configured

---

### POST /api/v1/billing/portal

Create a Stripe Customer Portal session to manage your subscription, view invoices, or cancel.

**Response 200**
```json
{
  "portal_url": "https://billing.stripe.com/p/..."
}
```

**Status codes**
- `200` OK
- `400` No billing account (must subscribe first)
- `503` Billing not configured

---

### GET /api/v1/billing/subscription

Get your current plan, limits, and usage.

**Response 200**
```json
{
  "plan": "free",
  "plan_name": "Free",
  "limits": {
    "max_entries": 1000,
    "max_producers": 2,
    "max_api_keys": 1,
    "max_storage_bytes": 52428800,
    "tombstone_retention_days": 7
  },
  "usage": {
    "entries": 150,
    "storage_bytes": 204800
  },
  "stripe_customer_id": null,
  "has_billing": true
}
```

---

### POST /api/v1/billing/webhook

Stripe webhook endpoint. Handles `checkout.session.completed`, `customer.subscription.updated`, `customer.subscription.deleted`, and `invoice.payment_failed` events. Stripe signature is verified automatically. No manual authentication required.

Configure in your Stripe dashboard to point to `https://your-domain.com/api/v1/billing/webhook`.

**Response 200**
```json
{
  "status": "ok"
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
