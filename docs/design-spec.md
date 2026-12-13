# Valt: Design Specification

**Date:** 2026-04-02
**Status:** Draft, revision 2 (post external review)

> **Status:** this is the design document. Where it differs from the code, the code and `docs/api-reference.md` win. Not implemented yet: gzip request bodies, tombstone purge jobs, a database check in the health endpoint, structured JSON logging, and Sentry release tagging.

---

## 1. What is Valt?

Valt is a self-hostable cloud sync platform for CLI tools. Any developer who builds a CLI tool that stores data locally (SQLite, JSON, config files) can use Valt to add cloud sync: push data up, pull it down on another machine, search across it.

Its first client is the bloon task management CLI. But the platform is generic. The API does not know or care what kind of data is being synced.

**Deployment model:** self-hosted with Docker Compose. Nothing is metered or billed: there are no quotas or usage counters.

---

## 2. Architecture

### Stack
- Python 3.13+, FastAPI, SQLAlchemy async, PostgreSQL 18
- Alembic for migrations
- Jinja2 + htmx + Bootstrap 5 for dashboard
- Docker Compose for deployment
- uv for package management

### Multi-tenancy
Each tenant (one per user account) gets a dedicated PostgreSQL schema (`tenant_{slug}`). This provides hard data isolation without separate databases.

The tenant schema contains a single generic table: **entries**. This is the core data model.

### Entry Model (the universal sync unit)
```
entries
  id              UUID PK
  change_seq      BIGINT NOT NULL        -- server-assigned monotonic sequence (sync cursor)
  producer        VARCHAR(100) NOT NULL   -- tool namespace: "bloon", "contextify", "calendar"
  kind            VARCHAR(100) NOT NULL   -- record type within producer: "task", "config"
  source_id       VARCHAR(255) NOT NULL    -- client-side unique ID for idempotent push
  schema_version  INTEGER DEFAULT 1       -- client content schema version (for evolution)
  content_hash    VARCHAR(64) NOT NULL    -- SHA-256 for dedup
  content         TEXT NOT NULL            -- the data (JSON). TEXT only for v1.
  metadata        JSONB                    -- tool-specific fields (indexed, filterable)
  version         INTEGER DEFAULT 1        -- entry version (incremented on update)
  is_deleted      BOOLEAN DEFAULT FALSE
  created_at      TIMESTAMPTZ
  updated_at      TIMESTAMPTZ
  deleted_at      TIMESTAMPTZ
  search_vector   TSVECTOR                -- FTS, auto-maintained via trigger
```

**Indexes:**
- `UNIQUE(producer, source_id)` -- idempotent push, namespaced per tool
- `INDEX(change_seq)` -- sync cursor queries
- `INDEX(producer, kind)` -- filtered pulls
- `INDEX(is_deleted, change_seq)` -- tombstone visibility window
- GIN index on `search_vector` -- FTS

**Key design decisions:**
- `producer` separates tool namespaces so bloon task "pd-42" and calendar event "42" never collide in a multi-tool tenant.
- `source_id` is NOT NULL. All synced records must have a client-assigned unique ID. This ensures the `UNIQUE(producer, source_id)` constraint is enforceable (PostgreSQL allows multiple NULLs in unique constraints, which would break idempotency).
- `change_seq` is a server-assigned monotonic BIGINT. **Write serialization per tenant** (via PostgreSQL advisory lock) ensures sequence values are assigned in commit order. See "Write Serialization" below.
- `schema_version` lets clients declare their content format version, enabling forward-compatible content evolution without server-side migrations.
- `content` is TEXT (JSON-serializable data only for v1). Binary payloads would need base64 encoding. Revisit if file sync is needed.
- Tombstones (`is_deleted=true`) remain visible in the change feed so all active clients can observe deletes. A retention window after which they are hard-purged is designed but not implemented.

### Write Serialization

**Problem:** PostgreSQL sequences are not commit-ordered. Transaction A can obtain seq=10, transaction B can obtain seq=11 and commit first. A client pulling with cursor > 11 would never see seq=10 when A eventually commits.

**Solution for v1:** Serialize all writes per tenant using PostgreSQL advisory locks. **Every code path that mutates entries and affects the sync feed** (push, delete, admin operations) must acquire `pg_advisory_xact_lock(tenant_id_hash)` at the start of the transaction. This ensures only one write transaction per tenant runs at a time, making sequence assignment effectively commit-ordered.

**Performance impact:** Negligible for v1's target workload (single user, sequential edits, low concurrency). Advisory locks are lightweight and released automatically at transaction end. If high-concurrency multi-user writes are needed in v2, replace with a commit-safe change log/outbox pattern.

```python
# In push handler:
async with db.begin():
    await db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"),
                     {"lock_id": tenant_lock_hash})
    # All entry inserts/updates happen here
    # change_seq assigned from sequence
    # Transaction commits, lock releases
```

### Public Schema Models (shared across tenants)
Extracted from Contextify Cloud with Valt-specific branding:

- **users** - email, hashed_password, is_active, is_verified
- **tenants** - name, slug, schema_name, owner_id, is_active
- **deleted_tenants** - account deletion requests and purge status
- **api_keys** - key_id, key_hash (bcrypt), tenant_id, name, last_used_at
- **sync_idempotency** - (tenant_id, key_id, idempotency_key) for push dedup
- **audit_log** - tenant_id, user_id, action, details

**Deferred to v2:** invitations, CLI login authorizations (RFC 8628), team members/roles

---

## 3. API Surface

### Sync (API key auth)
```
POST /api/v1/sync/push
  - Accepts array of entries (producer, kind, source_id, content, metadata, schema_version)
  - Identifies entries by (producer, source_id)
  - Server assigns change_seq on insert/update
  - All-or-nothing batch: entire push succeeds or fails atomically.
    If any entry fails validation (size limit, missing fields), the entire batch is rejected.
  - Duplicate (producer, source_id) within a single batch: rejected as invalid (400).
  - Existing live entries are overwritten when content, kind, metadata, or
    schema_version changes. version and change_seq advance.
  - Identical live entries and repeated tombstones are skipped.
  - A soft delete stores the incoming kind and advances change_seq so the
    tombstone appears in the pull feed.
  - Returns {created: N, updated: N, skipped: N, deleted: N}
  - Accepts uncompressed JSON. See the push limits below.

GET  /api/v1/sync/pull?cursor=<change_seq>&producers=<csv>&kinds=<csv>&limit=100
  - Cursor is change_seq (BIGINT), not a timestamp
  - Returns entries where change_seq > cursor, ordered by change_seq ASC
  - Includes tombstones (is_deleted=true) so clients can observe deletes
  - Filter by producer(s) and/or kind(s)
  - Returns {entries: [...], next_cursor: <change_seq>, has_more: bool}
  - If zero rows returned: next_cursor equals the caller's cursor (unchanged)
  - Clients must store and advance cursor locally after successful processing

GET  /api/v1/sync/status
  - Total entries and entry counts by producer and kind
  - Highest change_seq (for "am I up to date?" checks)
```

### Sync Contract Details

**Ordering guarantee:** `change_seq` is assigned by a PostgreSQL SEQUENCE at INSERT/UPDATE time. It is strictly monotonic within a tenant schema. Clients can rely on "all changes with seq > my_cursor" being complete and ordered.

**Conflict resolution (v1).** Last-write-wins by server receive order. When a push updates an existing entry, the server stores the incoming content, kind, metadata and schema version and increments version and change_seq. A kind change is visible in pulls for the new kind.

**Tombstone retention:** Deleted entries remain in the change feed (is_deleted=true) for the tenant's retention period. After that, a background job hard-purges them. Clients that haven't synced within the retention window must do a full resync (cursor=0).

**Batch atomicity.** Push rejects an invalid batch before writing entries. Invalid decoded fields and batch or entry size violations return `422`. Decoded strings cannot contain U+0000, including metadata keys and string values and the idempotency key. A raw body over its limit returns `413` before JSON parsing. Duplicate identities in a batch return `400`. An idempotency key can replay the original response for an identical request.

| Push setting | Default | Measured size |
|--------------|---------|---------------|
| `SYNC_MAX_REQUEST_BYTES` | 10,485,760 (10 MiB) | Raw HTTP body bytes per push |
| `SYNC_MAX_BATCH_SIZE` | 1,000 | Entries per push |
| `SYNC_MAX_CONTENT_BYTES` | 1,048,576 (1 MiB) | UTF-8 bytes of decoded content per entry |
| `SYNC_MAX_METADATA_BYTES` | 65,536 (64 KiB) | UTF-8 bytes of compact JSON metadata per entry, without forced ASCII escaping. Null counts as zero bytes. |

### Search (API key auth)
```
GET  /api/v1/search?q=<query>&kinds=<filter>&limit=50
  - PostgreSQL FTS across entry content
  - Filter by kind
  - Returns matching entries with highlighted snippets
```

### Auth (public)
```
POST /api/v1/auth/register    - email + password signup (until the first account exists, or while REGISTRATION_ENABLED=true)
POST /api/v1/auth/login       - returns JWT (httponly cookie + response body)
POST /api/v1/auth/api-keys    - create API key (JWT auth)
GET  /api/v1/auth/api-keys    - list keys (JWT auth)
DELETE /api/v1/auth/api-keys/{id} - revoke key (JWT auth)
```

### Account (JWT auth)
```
GET    /api/v1/account        - profile info
PATCH  /api/v1/account        - update profile (email, password)
DELETE /api/v1/account        - deactivate the account and record its purge request
GET    /api/v1/account/export - account and tenant metadata as JSON
```

### Health
```
GET    /api/v1/health         - {"status": "ok", "version": "0.1.0"}
```

### Deferred to v2
```
RFC 8628 CLI login without manual key copy (endpoints not designed yet)
GET  /api/v1/team/members     - Team management
POST /api/v1/team/members
GET  /api/v1/admin/stats      - Admin dashboard API
GET  /api/v1/admin/audit-log
PATCH /api/v1/admin/settings
```

---

## 4. Dashboard (Web UI)

Server-rendered Jinja2 + htmx + Bootstrap 5. Minimal for v1: just enough for account management and API key creation. Not a product differentiator, just table stakes.

**v1 pages:**
- Login / Register
- Settings: API key management (create, list, revoke), account info
- Sync status: total entries, entry counts by producer/kind, highest change_seq

**Deferred to v2:** Team management, admin pages, audit log viewer, entry browser, search UI, CLI login authorization page.

---

## 5. CLI Client

The `valt` CLI provides:

```
valt init [--server URL] [--key KEY] - setup: server URL + API key
valt push --file <path>       - push entries from a JSON/JSONL file
valt pull --kind <kind> --out <path> - pull entries to file
valt status                   - sync status
valt search <query>           - search entries
```

API keys are created and revoked in the dashboard (`/cloud/settings`) or through the API; a `valt keys` command group is not implemented.

The CLI is the reference client. Tool integrations (like bloon) use it as a library or call the API directly via httpx.

---

## 6. Security

### Authentication
- API key format: `vlt_<key_id(16hex)>_<secret(24hex)>` -- key_id for O(1) DB lookup, bcrypt hash of secret for verification
- JWT for dashboard sessions: HS256 (fixed), httponly cookie, Secure flag, SameSite=Lax
- JWT expiry: configurable (default 24h), no refresh tokens in v1
- Password hashing: bcrypt with work factor 12

### Session security
- CSRF protection: SameSite=Lax cookies + Origin header validation on state-changing requests authenticated by the session cookie (Bearer-JWT requests are exempt; browsers never send that header on their own)
- Session revocation: every JWT carries the user's `token_version`; a password change increments it, which ends every existing session (the caller's included)
- Cookie attributes: `HttpOnly`, `Secure` (in production), `SameSite=Lax`, `Path=/`

### Data isolation
- Schema-per-tenant PostgreSQL isolation (no cross-tenant queries possible)
- All tenant-scoped queries use explicit schema prefix, never `search_path`
- v1 is single-user per tenant (owner only, no RBAC beyond that)

### API security
- Rate limiting: auth endpoints (10/min), sync push (60/min), sync pull (120/min), search (30/min)
- Configurable raw-body, batch, content, and metadata limits on sync push
- CORS with configurable allowed origins
- Security headers: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`
- Docker: `no-new-privileges: true`

### Account lifecycle
- Deletion immediately deactivates the account, its tenants, and their API keys.
- The operator purges deactivated tenants past the grace period and prunes expired sync idempotency records. Both commands default to 30 days.
- The account export contains account and tenant metadata. Clients retrieve synced entries through the sync pull endpoint.

### Security checklist (must complete before accepting real user data)
- [ ] CSRF protection implemented and tested
- [ ] JWT cookie attributes verified in production
- [ ] Rate limiting tested under load
- [ ] Password reset flow implemented (v1: manual via admin, v2: self-serve)
- [ ] At-rest encryption position documented (rely on volume encryption for v1)
- [ ] Backup encryption configured
- [ ] Secret rotation procedure documented

---

## 7. Deployment & Operations

### Docker Compose deployment
```
docker compose up -d
```
Runs api + postgres. Entrypoint runs `alembic upgrade head` then starts uvicorn.

### Production stack
- Docker Compose on VPS or homeserver
- SSL via reverse proxy (Caddy preferred for auto-TLS, nginx as alternative)
- Tailscale for homeserver access
- Sentry for error monitoring (opt-in via SENTRY_DSN)
- Structured JSON logging in production (LOG_FORMAT=json)

### Backups (CRITICAL)
- **Automated PostgreSQL backups:** `pg_dump` via cron, daily at minimum
- **Backup storage:** encrypted, off-site (S3 or similar). Not on the same volume as the DB.
- **Backup verification:** weekly restore drill to a test instance (automated via script)
- **Backup retention:** 30 days of daily snapshots, 12 months of monthly snapshots
- Procedure: `pg_dump` piped through gzip and GPG; restore with `psql` (see docs/deployment.md)

### Migration safety
- All Alembic migrations must have both `upgrade()` and `downgrade()` functions
- Migration preflight: `alembic check` in CI to verify model/migration sync
- Rollback procedure: `alembic downgrade -1` documented and tested
- Tenant schema migrations run per-schema in a loop; failure on one schema must not block others

### Monitoring & Alerting
- Health endpoint: `/api/v1/health` returns DB connectivity status
- Disk space monitoring: alert at 80% usage
- DB connection pool monitoring: log pool exhaustion events
- Failed auth rate monitoring: alert on brute-force patterns
- Sentry: error tracking with release tagging via deploy script

### Recovery procedures (documented)
- **Bad migration shipped:** rollback via `alembic downgrade`, restore from backup if data-destructive
- **DB volume lost:** restore from latest backup, verify data integrity
- **Compromised API key:** revoke via dashboard or direct DB update, rotate affected keys
- **Full resync needed:** client sets cursor=0, pulls all entries

---

## 8. Design Decisions (Resolved)

1. **Content format:** TEXT only for v1 (JSON-serializable data). Binary payloads need base64 encoding. Revisit for file sync.

2. **Conflict resolution:** Last-write-wins by server receive order (not client timestamps). Server assigns change_seq at write time. No merge, no CRDTs. Sufficient for bloon's single-user sequential-edit pattern. If multi-user conflict resolution is needed later, it belongs in v2 with explicit conflict detection (base_version on push, 409 on mismatch).

3. **Multi-tool tenants:** One account, one tenant, multiple tools. The `producer` field namespaces entries so tools don't collide. `UNIQUE(producer, source_id)` per tenant schema.

4. **Sync cursor:** Server-assigned monotonic `change_seq` BIGINT via PostgreSQL SEQUENCE. Not timestamps. Eliminates clock skew, duplicate-timestamp, and cross-timezone issues.

5. **Tombstone lifecycle:** Deleted entries stay in the change feed for a retention window, after which a background job hard-purges them (not implemented yet). Clients that miss the window must full-resync (cursor=0).

6. **Content schema evolution:** `schema_version` field on entries lets clients declare format version. Server stores it but does not validate content structure. Clients handle forward/backward compatibility.

## 9. Open Questions (for v2)

1. Should the platform offer webhooks (push notifications on new entries)?
2. Should there be a bulk import endpoint for initial large-scale sync?
3. At what tenant count does schema-per-tenant need reconsidering?
4. Should the valt CLI be a separate PyPI package from the server?

---

## 10. File Structure (v1)

```
valt/
  src/valt/
    __init__.py
    cli.py                          # CLI entry point (valt push/pull/status/search/init)
    server/
      __init__.py
      main.py                       # FastAPI app
      config.py                     # Pydantic Settings
      database.py                   # Async engine, sessions, Base
      models.py                     # All SQLAlchemy models (public schema)
      schemas.py                    # Pydantic request/response schemas
      middleware/
        __init__.py
        auth.py                     # API key auth (split key_id/secret, bcrypt)
        jwt_auth.py                 # JWT cookie session auth
        rate_limit.py               # Per-endpoint rate limiting
        logging.py                  # Structured logging with tenant context
        request_id.py               # X-Request-ID header injection
      routers/
        __init__.py
        health.py                   # /api/v1/health
        auth.py                     # register, login, API key CRUD
        sync.py                     # push, pull, status
        search.py                   # full-text search
        account.py                  # profile, update, delete, export
        dashboard.py                # Web UI routes (login, settings, sync status)
      services/
        __init__.py
        tenant.py                   # Provisioning, per-tenant schema creation
        tenant_schema.py            # Schema resolution helper
        audit.py                    # Audit log writer
        maintenance.py              # Deleted tenant purge and idempotency cleanup
      templates/
        base.html
        cloud/
          login.html
          register.html
          settings.html             # API keys + account info
          sync_status.html          # Entry counts by producer and kind
        partials/
          api_key_row.html
      static/
        dashboard.css
  tests/
    __init__.py
    conftest.py                     # Fixtures: test DB, test client, test tenant
    test_auth.py
    test_sync.py
    test_search.py
    test_tenant.py
    test_cli.py
  alembic/
    env.py
    versions/
      001_initial_public_schema.py
      002_tenant_schema_template.py  # entries table + change_seq sequence
  alembic.ini
  docs/
    design-spec.md                  # This file
  scripts/
    migration_smoke.py              # Seeded upgrade/downgrade proof for migrations
  Dockerfile
  docker-compose.yml
  entrypoint.sh
  pyproject.toml
  .env.example
  .gitignore
  .dockerignore
  README.md
  AGENTS.md
  CLAUDE.md -> AGENTS.md
```
