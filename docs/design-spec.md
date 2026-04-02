# Valt: Design Specification

**Date:** 2026-04-02
**Status:** Draft, revision 2 (post external review)

---

## 1. What is Valt?

Valt is a hosted cloud sync platform for CLI tools. Any developer who builds a CLI tool that stores data locally (SQLite, JSON, config files) can use Valt to add cloud sync: push data up, pull it down on another machine, search across it.

The first product built on Valt is **bloon cloud**, a paid sync offering for the bloon task management CLI. But the platform is generic. The API does not know or care what kind of data is being synced.

**Business model:** Hosted SaaS at valt.example.com. Free tier with limits, paid tier via Stripe. The codebase is open-source and can be self-hosted via Docker Compose, but self-hosting is not a first-class product offering in v1. The focus is the hosted service.

---

## 2. Architecture

### Stack
- Python 3.13+, FastAPI, SQLAlchemy async, PostgreSQL 18
- Alembic for migrations
- Jinja2 + htmx + Bootstrap 5 for dashboard
- Stripe for billing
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
  producer        VARCHAR(100) NOT NULL   -- tool namespace: "bloon", "contextify", "gcal"
  kind            VARCHAR(100) NOT NULL   -- record type within producer: "task", "config"
  source_id       VARCHAR(255) NOT NULL    -- client-side unique ID for idempotent push
  schema_version  INTEGER DEFAULT 1       -- client content schema version (for evolution)
  content_hash    VARCHAR(64) NOT NULL    -- SHA-256 for dedup
  content         TEXT NOT NULL            -- the data (JSON). TEXT only for v1.
  metadata        JSONB                    -- tool-specific fields (indexed, filterable)
  device_id       VARCHAR(255)             -- which device pushed this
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
- `producer` separates tool namespaces so bloon task "bl-42" and gcal event "42" never collide in a multi-tool tenant.
- `source_id` is NOT NULL. All synced records must have a client-assigned unique ID. This ensures the `UNIQUE(producer, source_id)` constraint is enforceable (PostgreSQL allows multiple NULLs in unique constraints, which would break idempotency).
- `change_seq` is a server-assigned monotonic BIGINT. **Write serialization per tenant** (via PostgreSQL advisory lock) ensures sequence values are assigned in commit order. See "Write Serialization" below.
- `schema_version` lets clients declare their content format version, enabling forward-compatible content evolution without server-side migrations.
- `content` is TEXT (JSON-serializable data only for v1). Binary payloads would need base64 encoding. Revisit if file sync is needed.
- Tombstones (`is_deleted=true`) remain visible in the change feed for the tenant's plan retention period (7 days free, 90 days pro) so all active clients can observe deletes before they are hard-purged.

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
- **tenants** - name, slug, schema_name, owner_id, plan, is_active, entry_count, storage_bytes
- **deleted_tenants** - tombstone for GDPR purge tracking
- **api_keys** - key_id, key_hash (bcrypt), tenant_id, name, last_used_at
- **devices** - device_id, tenant_id, name, last_seen_at
- **usage_events** - tenant_id, event_type, count (for metering)
- **processed_events** - dedup for usage event processing
- **sync_idempotency** - (tenant_id, key_id, idempotency_key) for push dedup
- **sync_sessions** - tracking push/pull sessions per device
- **audit_log** - tenant_id, user_id, action, details

**Deferred to v2:** invitations, device_authorizations (RFC 8628), team members/roles

---

## 3. API Surface

### Sync (API key auth)
```
POST /api/v1/sync/push
  - Accepts array of entries (producer, kind, source_id, content, metadata, schema_version)
  - Idempotent via (producer, source_id) + content_hash
  - Server assigns change_seq on insert/update
  - All-or-nothing batch: entire push succeeds or fails atomically.
    If any entry fails validation (size limit, missing fields), the entire batch is rejected.
  - Duplicate (producer, source_id) within a single batch: rejected as invalid (400).
  - Conflict rule: if (producer, source_id) exists and content_hash differs,
    server overwrites (last-write-wins by server receive order). version increments.
  - No-op rule: if (producer, source_id) exists and content_hash matches,
    server returns "skipped". Does NOT bump version or change_seq.
  - Deletes: client sends is_deleted=true. Server sets deleted_at, increments
    change_seq so tombstone appears in pull feed.
  - Returns {created: N, updated: N, skipped: N, deleted: N}
  - Request size cap: 5MB. Per-entry size cap: 1MB. Max batch: 1000 entries.
  - Supports gzip request body (Content-Encoding: gzip).

GET  /api/v1/sync/pull?cursor=<change_seq>&producers=<csv>&kinds=<csv>&limit=100
  - Cursor is change_seq (BIGINT), not a timestamp
  - Returns entries where change_seq > cursor, ordered by change_seq ASC
  - Includes tombstones (is_deleted=true) so clients can observe deletes
  - Filter by producer(s) and/or kind(s)
  - Returns {entries: [...], next_cursor: <change_seq>, has_more: bool}
  - If zero rows returned: next_cursor equals the caller's cursor (unchanged)
  - Clients must store and advance cursor locally after successful processing

GET  /api/v1/sync/status
  - Entry counts by producer and kind
  - Last sync time per device
  - Highest change_seq (for "am I up to date?" checks)
```

### Sync Contract Details

**Ordering guarantee:** `change_seq` is assigned by a PostgreSQL SEQUENCE at INSERT/UPDATE time. It is strictly monotonic within a tenant schema. Clients can rely on "all changes with seq > my_cursor" being complete and ordered.

**Conflict resolution (v1):** Last-write-wins by server receive order. When a push updates an existing entry (same producer + source_id), the server overwrites content/metadata, increments version and change_seq. No merge. This is sufficient for bloon's single-user sequential-edit pattern.

**Tombstone retention:** Deleted entries remain in the change feed (is_deleted=true) for the tenant's retention period. After that, a background job hard-purges them. Clients that haven't synced within the retention window must do a full resync (cursor=0).

**Batch atomicity:** Push is all-or-nothing. If any entry in the batch fails validation (missing required fields, exceeds size cap, invalid producer/kind format), the entire batch is rejected with a 400 response listing the specific validation errors. No entries are written. This makes client retry logic trivial: retry the entire batch. The idempotency key + content_hash ensures retries of already-processed entries are skipped.

### Search (API key auth)
```
GET  /api/v1/search?q=<query>&kinds=<filter>&limit=50
  - PostgreSQL FTS across entry content
  - Filter by kind
  - Returns matching entries with highlighted snippets
```

### Auth (public)
```
POST /api/v1/auth/register    - email + password signup (when ENABLE_REGISTRATION=true)
POST /api/v1/auth/login       - returns JWT (httponly cookie + response body)
POST /api/v1/auth/api-keys    - create API key (JWT auth)
GET  /api/v1/auth/api-keys    - list keys (JWT auth)
DELETE /api/v1/auth/api-keys/{id} - revoke key (JWT auth)
```

### Account (JWT auth)
```
GET    /api/v1/account        - profile info
PATCH  /api/v1/account        - update profile (email, password)
DELETE /api/v1/account        - request account deletion (starts purge lifecycle)
GET    /api/v1/account/export - GDPR data export (ZIP of all tenant data)
```

### Billing (JWT auth)
```
POST   /api/v1/billing/checkout     - create Stripe checkout session
POST   /api/v1/billing/portal       - create Stripe customer portal session
GET    /api/v1/billing/subscription  - current plan info
POST   /api/v1/billing/webhook      - Stripe webhook handler (signature verified)
```

### Health
```
GET    /api/v1/health         - {"status": "ok", "version": "0.1.0"}
```

### Deferred to v2
```
POST /api/v1/auth/device      - RFC 8628 device auth (CLI login without manual key copy)
GET  /api/v1/auth/device/{code}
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
- Billing: current plan, upgrade via Stripe checkout, invoices via Stripe portal
- Sync status: entry counts by producer/kind, last sync per device, highest change_seq

**Deferred to v2:** Team management, admin pages, audit log viewer, entry browser, search UI, device authorization page.

---

## 5. CLI Client

The `valt` CLI is installed via pip and provides:

```
valt init                     - interactive setup: server URL + API key (or device auth flow)
valt push --file <path>       - push entries from a JSON/JSONL file
valt pull --kind <kind> --out <path> - pull entries to file
valt status                   - sync status
valt search <query>           - search entries
valt keys list                - list API keys
valt keys create <name>       - create API key
valt keys revoke <id>         - revoke API key
```

The CLI is the reference client. Tool integrations (like bloon) use it as a library or call the API directly via httpx.

---

## 6. Billing / Plans

### v1 Plan tiers (single-user only, no team tier)
| Feature | Free | Pro ($9/mo) |
|---------|------|-------------|
| Entries | 1,000 | 500,000 |
| Producers | 2 | 10 |
| API keys | 1 | 5 |
| Storage | 50 MB | 5 GB |
| Search | Yes | Yes |
| Tombstone retention | 7 days | 90 days |
| Support | Community | Email |

No "unlimited" anything. All limits are bounded and enforceable. Limits can be raised later; lowering them is painful.

The Team tier ($29/mo, multi-user, invitations, roles) is deferred to v2.

### Stripe integration
- Product and price creation via `scripts/stripe_setup.py`
- Checkout session for upgrades
- Customer portal for invoices/cancellation
- Webhook handler for subscription lifecycle (checkout.session.completed, customer.subscription.updated/deleted, invoice.payment_failed)
- Webhook signature verification via `stripe.Webhook.construct_event()`
- Plan enforcement via middleware: check entry count, storage, and producer limits before accepting pushes. Return 402 with clear error if over limit.

### Plan enforcement flow
```
Push request arrives
  -> Authenticate via API key
  -> Load tenant plan + current usage
  -> Check: entry_count < plan.max_entries?
  -> Check: storage_bytes < plan.max_storage?
  -> Check: producer count < plan.max_producers?
  -> If any limit exceeded: 402 Payment Required
     {"error": "plan_limit_exceeded", "limit": "entries", "current": 1000, "max": 1000}
  -> Process push
  -> Update usage counters
```

---

## 7. Security

### Authentication
- API key format: `vlt_<key_id(16hex)>_<secret(24hex)>` -- key_id for O(1) DB lookup, bcrypt hash of secret for verification
- JWT for dashboard sessions: httponly cookie, Secure flag, SameSite=Lax
- JWT expiry: configurable (default 24h), no refresh tokens in v1
- Password hashing: bcrypt with work factor 12

### Session security
- CSRF protection: SameSite=Lax cookies + Origin header validation on state-changing requests
- Session rotation: new JWT issued on login, old sessions not explicitly revoked (stateless JWT)
- Cookie attributes: `HttpOnly`, `Secure` (in production), `SameSite=Lax`, `Path=/`

### Data isolation
- Schema-per-tenant PostgreSQL isolation (no cross-tenant queries possible)
- All tenant-scoped queries use explicit schema prefix, never `search_path`
- v1 is single-user per tenant (owner only, no RBAC beyond that)

### API security
- Rate limiting: auth endpoints (10/min), sync push (60/min), sync pull (120/min), search (30/min)
- Request size limits: 5MB per push request, 1MB per entry
- CORS with configurable allowed origins
- Security headers: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`
- Docker: `no-new-privileges: true`

### Billing security
- Stripe webhook signature verification via `stripe.Webhook.construct_event()`
- Checkout sessions created server-side only
- No client-side price manipulation possible

### GDPR compliance
- Account deletion with purge lifecycle (request -> grace period -> hard purge)
- Data export endpoint (ZIP of all tenant entries + account data)
- Tombstone purge after retention period
- Audit logging for all sensitive operations (login, key create/revoke, data delete)

### Security checklist (must complete before accepting real user data)
- [ ] CSRF protection implemented and tested
- [ ] JWT cookie attributes verified in production
- [ ] Rate limiting tested under load
- [ ] Stripe webhook signature verification tested
- [ ] Password reset flow implemented (v1: manual via admin, v2: self-serve)
- [ ] At-rest encryption position documented (rely on volume encryption for v1)
- [ ] Backup encryption configured
- [ ] Secret rotation procedure documented

---

## 8. Deployment & Operations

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

### Deploy script
`scripts/deploy.sh` -- SSH to server, pull latest, rebuild, health check, rollback on failure.

### Backups (CRITICAL)
- **Automated PostgreSQL backups:** `pg_dump` via cron, daily at minimum
- **Backup storage:** encrypted, off-site (S3 or similar). Not on the same volume as the DB.
- **Backup verification:** weekly restore drill to a test instance (automated via script)
- **Backup retention:** 30 days of daily snapshots, 12 months of monthly snapshots
- Script: `scripts/backup.sh` -- pg_dump, encrypt with GPG, upload to storage
- Script: `scripts/restore.sh` -- download, decrypt, pg_restore to fresh DB, verify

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

## 9. Relationship to Contextify Cloud

Valt is NOT a fork. It's a new project that uses the same patterns and architecture proven in Contextify Cloud. Specifically:

**Carried over (patterns, not code):**
- Schema-per-tenant PostgreSQL isolation
- Split API key auth (key_id + hashed secret)
- Cursor-based sync protocol
- RBAC with role hierarchy
- Stripe billing integration pattern
- Jinja2 + htmx dashboard pattern
- Docker Compose deployment
- Alembic migration approach
- Middleware stack (rate limit, logging, metrics, request ID, CORS)
- GDPR purge lifecycle
- RFC 8628 device auth for CLI

**Different from Contextify Cloud:**
- Single generic `entries` table instead of transcripts/entries/tools/summaries
- No project/repo grouping concept
- No activity feed or analytics (generic entry browser instead)
- Valt branding, `vlt_` key prefix, valt.example.com domain
- Simpler per-tenant schema (just entries + search_vector, not 7 tables)
- Plan names/limits designed for generic sync, not conversation storage

**Future:** Contextify Cloud may eventually use Valt as its backend layer, adding Contextify-specific tables and views on top. But that's out of scope.

---

## 10. Implementation Strategy (Trimmed v1)

The external review recommended building a much narrower "bloon-first generic core" and deferring platform features until the sync contract is proven in production. This implementation plan follows that guidance.

### Phase 1: Core Server (get push/pull working)
1. FastAPI app skeleton, config, database setup
2. Public schema models (users, tenants, api_keys, devices, sync_idempotency, audit_log) + Alembic migrations
3. Tenant provisioning: create PostgreSQL schema with entries table + change_seq sequence
4. Auth: register, login (JWT), API key create/list/revoke
5. Sync push endpoint with idempotency, change_seq assignment, size limits
6. Sync pull endpoint with change_seq cursor, producer/kind filters
7. Sync status endpoint
8. Search endpoint with PostgreSQL FTS

### Phase 2: Deployment & Operations
9. Docker Compose (api + postgres), Dockerfile, entrypoint
10. Backup script (pg_dump + encrypt + upload)
11. Restore script + verification
12. Health endpoint with DB connectivity check
13. Deploy script (SSH, pull, rebuild, health check, rollback)
14. Sentry integration (opt-in)
15. CI/CD: GitHub Actions for ruff, mypy, pytest, alembic check

### Phase 3: Product (make it sellable)
16. Stripe billing: setup script, checkout, portal, webhook handler
17. Plan limits enforcement middleware
18. Dashboard: login, register, settings (API keys), billing, sync status
19. CSRF protection, cookie security hardening
20. Account deletion + GDPR data export

### Phase 4: Client & Integration
21. CLI client: valt init, push, pull, status, search
22. bloon integration: bloon cloud push/pull/status
23. Homeserver deployment on home server
24. Landing page at valt.example.com (minimal: what it is, pricing, signup link)

### Explicitly deferred to v2
- Team members, invitations, RBAC beyond owner
- Device auth (RFC 8628)
- Admin dashboard pages
- Audit log viewer
- Entry browser in dashboard
- Search UI in dashboard
- Self-host as first-class product (works for you, not documented for others)
- Team pricing tier

---

## 11. Design Decisions (Resolved)

1. **Content format:** TEXT only for v1 (JSON-serializable data). Binary payloads need base64 encoding. Revisit for file sync.

2. **Conflict resolution:** Last-write-wins by server receive order (not client timestamps). Server assigns change_seq at write time. No merge, no CRDTs. Sufficient for bloon's single-user sequential-edit pattern. If multi-user conflict resolution is needed later, it belongs in v2 with explicit conflict detection (base_version on push, 409 on mismatch).

3. **Multi-tool tenants:** One account, one tenant, multiple tools. The `producer` field namespaces entries so tools don't collide. `UNIQUE(producer, source_id)` per tenant schema.

4. **Sync cursor:** Server-assigned monotonic `change_seq` BIGINT via PostgreSQL SEQUENCE. Not timestamps. Eliminates clock skew, duplicate-timestamp, and cross-timezone issues.

5. **Tombstone lifecycle:** Deleted entries stay in the change feed for the tenant's retention period (7 days free, 90 days pro). Background job hard-purges expired tombstones. Clients that miss the window must full-resync (cursor=0).

6. **Content schema evolution:** `schema_version` field on entries lets clients declare format version. Server stores it but does not validate content structure. Clients handle forward/backward compatibility.

## 12. Open Questions (for v2)

1. Should the platform offer webhooks (push notifications on new entries)?
2. Should there be a bulk import endpoint for initial large-scale sync?
3. At what tenant count does schema-per-tenant need reconsidering?
4. Should the valt CLI be a separate PyPI package from the server?

---

## 13. File Structure (v1)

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
        billing.py                  # Stripe checkout, portal, webhook
        dashboard.py                # Web UI routes (login, settings, billing, sync status)
      services/
        __init__.py
        tenant.py                   # Provisioning, per-tenant schema creation
        tenant_schema.py            # Schema resolution helper
        billing.py                  # Stripe gateway
        billing_config.py           # Plan definitions and limits
        plan_limits.py              # Plan enforcement
        audit.py                    # Audit log writer
        purge.py                    # Background tombstone purge
      templates/
        base.html
        cloud/
          login.html
          register.html
          settings.html             # API keys + account info
          billing.html              # Plan + Stripe portal
          sync_status.html          # Entry counts, device info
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
    test_billing.py
    test_tenant.py
    test_cli.py
  alembic/
    env.py
    versions/
      001_initial_public_schema.py
      002_tenant_schema_template.py  # entries table + change_seq sequence
  alembic.ini
  docs/
    platform-vision.md
    design-spec.md                  # This file
    bloon-migration.md
  scripts/
    stripe_setup.py                 # Create Stripe products/prices
    deploy.sh                       # SSH deploy with health check + rollback
    backup.sh                       # pg_dump + encrypt + upload
    restore.sh                      # download + decrypt + pg_restore + verify
  Dockerfile
  docker-compose.yml
  docker-compose.prod.yml
  entrypoint.sh
  pyproject.toml
  .env.example
  .gitignore
  .dockerignore
  README.md
  AGENTS.md
  CLAUDE.md -> AGENTS.md
  project-config.yaml
```
