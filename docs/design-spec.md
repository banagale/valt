# Valt: Design Specification

**Date:** 2026-04-02
**Status:** Draft, pending review

---

## 1. What is Valt?

Valt is a hosted cloud sync platform for CLI tools. Any developer who builds a CLI tool that stores data locally (SQLite, JSON, config files) can use Valt to add cloud sync: push data up, pull it down on another machine, search across it.

The first product built on Valt is **bloon cloud**, a paid sync offering for the bloon task management CLI. But the platform is generic. The API does not know or care what kind of data is being synced.

**Business model:** Hosted SaaS at valt.example.com. Free tier with limits, paid tiers via Stripe. Also self-hostable via Docker Compose for users who want to run their own instance.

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
  kind            VARCHAR(100) NOT NULL  -- open string: "task", "config", etc.
  source_id       VARCHAR(255)           -- client-side unique ID for idempotent push
  content_hash    VARCHAR(64) NOT NULL   -- SHA-256 for dedup
  content         TEXT NOT NULL           -- the data (typically JSON)
  metadata        JSONB                   -- tool-specific fields
  device_id       VARCHAR(255)            -- which device pushed this
  version         INTEGER DEFAULT 1
  is_deleted      BOOLEAN DEFAULT FALSE
  created_at      TIMESTAMPTZ
  updated_at      TIMESTAMPTZ
  deleted_at      TIMESTAMPTZ
  search_vector   TSVECTOR               -- FTS, auto-maintained via trigger
```

UNIQUE constraint on `(source_id)` within tenant schema for idempotent push.

This is intentionally flat and generic. A bloon task, a contextify transcript, a gcal event, an agent config file -- they all become entries with different `kind` values and tool-specific `metadata`.

### Public Schema Models (shared across tenants)
Extracted from Contextify Cloud with Valt-specific branding:

- **users** - email, hashed_password, is_active, is_verified
- **tenants** - name, slug, schema_name, owner_id, plan, is_active, entry_count, storage_bytes
- **deleted_tenants** - tombstone for GDPR purge tracking
- **api_keys** - key_id, key_hash (bcrypt), tenant_id, name, last_used_at
- **devices** - device_id, tenant_id, name, last_seen_at
- **invitations** - email, tenant_id, role, token, status
- **usage_events** - tenant_id, event_type, count (for metering)
- **processed_events** - dedup for usage event processing
- **sync_idempotency** - (tenant_id, key_id, idempotency_key) for push dedup
- **sync_sessions** - tracking push/pull sessions per device
- **audit_log** - tenant_id, user_id, action, details
- **device_authorizations** - RFC 8628 device auth flow for CLI login

---

## 3. API Surface

### Sync (API key auth)
```
POST /api/v1/sync/push
  - Accepts array of entries (kind, source_id, content, metadata)
  - Idempotent via source_id + content_hash
  - Returns created/updated/skipped counts

GET  /api/v1/sync/pull?cursor=<timestamp>&kinds=<comma-sep>&limit=100
  - Cursor-based incremental sync
  - Filter by kind(s)
  - Returns entries + next cursor

GET  /api/v1/sync/status
  - Entry counts by kind, last sync time, device info
```

### Search (API key auth)
```
GET  /api/v1/search?q=<query>&kinds=<filter>&limit=50
  - PostgreSQL FTS across entry content
  - Filter by kind
  - Returns matching entries with highlighted snippets
```

### Auth (public)
```
POST /api/v1/auth/register    - email + password signup
POST /api/v1/auth/login       - returns JWT
POST /api/v1/auth/api-keys    - create API key (JWT auth)
GET  /api/v1/auth/api-keys    - list keys (JWT auth)
DELETE /api/v1/auth/api-keys/{id} - revoke key (JWT auth)
POST /api/v1/auth/device      - RFC 8628 device auth (for CLI login)
GET  /api/v1/auth/device/{code} - poll device auth status
```

### Account (JWT auth)
```
GET    /api/v1/account        - profile info
PATCH  /api/v1/account        - update profile
DELETE /api/v1/account        - request account deletion
GET    /api/v1/account/export - GDPR data export
```

### Team (JWT auth, owner/admin)
```
GET    /api/v1/team/members   - list members
POST   /api/v1/team/members   - invite member
PATCH  /api/v1/team/members/{id} - update role
DELETE /api/v1/team/members/{id} - remove member
```

### Billing (JWT auth)
```
POST   /api/v1/billing/checkout     - create Stripe checkout session
POST   /api/v1/billing/portal       - create Stripe customer portal session
GET    /api/v1/billing/subscription  - current plan info
POST   /api/v1/billing/webhook      - Stripe webhook handler
```

### Admin (JWT auth, owner/admin)
```
GET    /api/v1/admin/stats    - tenant usage stats
GET    /api/v1/admin/audit-log - audit log entries
PATCH  /api/v1/admin/settings  - tenant settings (retention, etc.)
```

### Health
```
GET    /api/v1/health         - {"status": "ok", "version": "0.1.0"}
```

---

## 4. Dashboard (Web UI)

Server-rendered Jinja2 + htmx. Pages:

**Generic (all users):**
- Login / Register
- Settings (API keys, account info)
- Billing (plan, invoices, upgrade/downgrade)
- Team management (invite, roles)
- Admin (tenant stats, audit log, settings)
- Device authorization (approve CLI login)
- Accept invitation

**Data pages (simple, generic):**
- Entry browser: paginated list of entries, filter by kind
- Search: full-text search with results
- Sync status: last sync per device, entry counts by kind

Unlike Contextify Cloud's dashboard which has Contextify-specific views (activity feed, project explorer, analytics), Valt's dashboard is generic. It shows entries, not transcripts.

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

### Plan tiers
| Feature | Free | Pro ($9/mo) | Team ($29/mo) |
|---------|------|-------------|---------------|
| Entries | 1,000 | 100,000 | Unlimited |
| Kinds | 3 | Unlimited | Unlimited |
| API keys | 1 | 5 | 25 |
| Team members | 1 | 1 | 10 |
| Search | Basic | Full | Full |
| Retention | 30 days | 1 year | Unlimited |
| Support | Community | Email | Priority |

### Stripe integration
- Product and price creation via setup script
- Checkout session for upgrades
- Customer portal for invoices/cancellation
- Webhook handler for subscription lifecycle events
- Plan enforcement via middleware (check limits before push)

---

## 7. Security

- API key format: `vlt_<key_id(16hex)>_<secret(24hex)>` -- key_id for O(1) lookup, bcrypt hash of secret
- JWT for dashboard sessions (httponly cookie)
- Schema-per-tenant isolation (no cross-tenant data access possible)
- RBAC: owner, admin, member, viewer roles
- Rate limiting on auth endpoints + sync/search endpoints
- CORS with configurable allowed origins
- Security headers (no-new-privileges in Docker)
- GDPR: account deletion with purge lifecycle, data export endpoint
- Audit logging for all sensitive operations

---

## 8. Deployment

### Self-hosted (Docker Compose)
```
docker compose up -d
```
Runs api + postgres. Entrypoint runs Alembic migrations then starts uvicorn.

### Production
- Docker Compose on VPS or homeserver
- SSL via reverse proxy (nginx/caddy)
- Tailscale for homeserver access
- Sentry for error monitoring (opt-in)
- Structured JSON logging in production

### Deploy script
`scripts/deploy.sh` - SSH to server, pull latest, rebuild, health check.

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

## 10. Implementation Strategy

### Phase 1: Core (get bloon syncing)
1. FastAPI app skeleton, config, database setup
2. Public schema models + Alembic migrations
3. Auth: register, login, JWT, API keys
4. Tenant provisioning with per-tenant schema (entries table)
5. Sync push/pull/status endpoints
6. Search endpoint with FTS
7. Docker Compose deployment
8. CLI client (init, push, pull, status, search)

### Phase 2: Product (make it sellable)
9. Stripe billing integration
10. Plan limits enforcement
11. Dashboard: login, register, settings, API keys, billing
12. Team management (invite, roles)
13. Landing page at valt.example.com
14. Deploy script + homeserver deployment

### Phase 3: Polish
15. Device auth flow (CLI login without manual API key copy)
16. GDPR: account deletion, data export, purge lifecycle
17. Audit logging
18. Admin dashboard pages
19. Error monitoring (Sentry)
20. CI/CD pipeline

---

## 11. Open Design Decisions

1. **Should entries store raw bytes or always text?** Current design uses TEXT for content. Binary data would need base64 encoding. This is fine for JSON-serializable data (tasks, configs, transcripts) but not ideal for file sync. Decision: TEXT only for v1, revisit if file sync is needed.

2. **Conflict resolution on push.** If two devices push different content for the same source_id, which wins? Current design: last-write-wins based on updated_at. The content_hash prevents duplicate pushes of identical data. This is sufficient for bloon (single user, sequential edits).

3. **Multi-tool tenants.** Can one tenant store entries from multiple tools (bloon + gcal)? Yes, that's what the `kind` field is for. One account, one tenant, multiple tools pushing different kinds. This is a feature, not a limitation.

---

## 12. File Structure

```
valt/
  src/valt/
    __init__.py
    cli.py                          # CLI entry point
    server/
      __init__.py
      main.py                       # FastAPI app
      config.py                     # Settings
      database.py                   # Engine, sessions
      models.py                     # All SQLAlchemy models
      schemas.py                    # Pydantic request/response schemas
      middleware/
        __init__.py
        auth.py                     # API key auth
        jwt_auth.py                 # JWT session auth
        rate_limit.py               # Rate limiting
        logging.py                  # Structured logging
        request_id.py               # Request ID header
      routers/
        __init__.py
        health.py
        auth.py
        sync.py
        search.py
        account.py
        team.py
        billing.py
        admin.py
        device_auth.py
        dashboard.py                # Web UI routes
      services/
        __init__.py
        tenant.py                   # Provisioning, schema creation
        tenant_schema.py            # Schema resolution
        billing.py                  # Stripe integration
        billing_config.py           # Plan definitions
        plan_limits.py              # Plan enforcement
        email.py                    # SMTP
        invitations.py
        team.py
        audit.py
        purge.py
        admin.py
      templates/
        base.html
        cloud/
          login.html
          register.html
          settings.html
          billing.html
          plans.html
          team.html
          admin.html
          audit_log.html
          device.html
          accept_invite.html
          entries.html              # Generic entry browser
          search.html               # Generic search
          sync_status.html          # Generic sync status
        partials/
          api_key_row.html
          member_row.html
          invitation_row.html
          invoice_row.html
          entry_row.html            # Generic entry display
          search_result.html
      static/
        dashboard.css
  tests/
    __init__.py
    conftest.py
    test_cli.py
    test_auth.py
    test_sync.py
    test_search.py
    test_billing.py
    test_tenant.py
  alembic/
    env.py
    versions/
      001_initial_public_schema.py
      002_initial_tenant_schema.py
  alembic.ini
  docs/
    platform-vision.md
    design-spec.md                  # This file
    extraction-plan.md
    bloon-migration.md
  scripts/
    stripe_setup.py
    deploy.sh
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
