# Valt

**File note:** `CLAUDE.md` is a symlink to this file (`AGENTS.md`). Edit `AGENTS.md` directly.

Contributor guide for humans and AI coding agents working in this repository.

Valt is a generic, self-hostable sync backend for CLI tools. It provides push/pull data synchronization, API key auth, schema-per-tenant isolation in PostgreSQL, and full-text search, plus a Python client SDK and a small `valt` CLI.

## Architecture

- **Stack:** Python 3.13+, FastAPI, PostgreSQL, Docker Compose, uv
- **Sync protocol:** Cursor-based, idempotent, content-addressed push/pull
- **Isolation:** Schema-per-tenant in PostgreSQL
- **Auth:** API key (`vlt_<key_id>_<secret>`) for sync, JWT httponly cookie for dashboard
- **Deployment:** Docker Compose on any host (a home server on a private network, or a VPS behind a reverse proxy)

## Design Principles

1. **Keep the sync protocol generic.** The `kind` field is an open string. Never add tool-specific types to the core API. Tool-specific metadata goes in `metadata` (JSONB).
2. **Tenant provisioning is tool-agnostic.** Configuration and retention must not have tool-specific fields in the base model.
3. **Don't couple dashboards to specific data shapes.** Tool-specific visualizations belong in extensions, not the core.
4. **Homeserver deployment stays generic.** Docker Compose must work regardless of which tool's data is being hosted.
5. **Justified complexity.** Every abstraction must earn its keep.

## Core API Surface

```
POST /api/v1/sync/push       -- push entries (idempotent with idempotency_key)
GET  /api/v1/sync/pull        -- pull entries (cursor-based, incremental)
GET  /api/v1/sync/status      -- sync status, entry counts by producer and kind
GET  /api/v1/search           -- full-text search across tenant entries
POST /api/v1/auth/register    -- user registration
POST /api/v1/auth/login       -- login (returns JWT cookie)
POST /api/v1/auth/api-keys    -- API key CRUD
GET  /api/v1/health           -- health check
GET  /api/v1/account          -- account management, export, deletion
```

See `docs/api-reference.md` for full endpoint documentation.

## CLI Commands

```
valt init          -- interactive setup (server URL + API key)
valt push          -- push entries from a JSON or JSONL file
valt pull          -- pull entries (cursor, producer/kind filters)
valt status        -- sync status
valt search        -- full-text search
```

The CLI is a thin layer over the client SDK in `src/valt/client/`. Run `valt <command> --help` for flags; README.md is regenerated from that output.

## File Structure

```
src/valt/
  __init__.py                     # Version
  cli.py                          # CLI entry point (Click, uses valt.client)
  client/                         # Python client SDK (Valt, Entry, services, cursor store)
  server/
    main.py                       # App factory, middleware stack, served ASGI assembly
    config.py                     # Settings (env vars, LRU cached)
    database.py                   # AsyncSession, engine setup
    models.py                     # SQLAlchemy ORM (User, Tenant, ApiKey, etc.)
    schemas.py                    # Pydantic request/response models
    monitoring.py                 # Optional Sentry init
    middleware/
      auth.py                     # API key auth (vlt_ prefix, bcrypt)
      jwt_auth.py                 # JWT cookie auth (dashboard, owner_id check)
      rate_limit.py               # Token bucket rate limiter
      request_id.py               # X-Request-ID propagation
      security_headers.py         # CSP, HSTS (https only) and other response headers
    routers/
      sync.py                     # Push/pull/status (advisory lock, idempotency)
      search.py                   # PostgreSQL FTS
      auth.py                     # Register, login, API key management
      account.py                  # Account settings, export, deletion
      dashboard.py                # Dashboard endpoints
      health.py                   # Health check
    services/
      identity.py                 # Canonical email, registration gate, login, active tenant
      passwords.py                # Password rules, bcrypt hashing (threaded helpers, dummy hash)
      tenant.py                   # Tenant provisioning
      tenant_schema.py            # Schema name lookup + validation
    static/                       # dashboard.css, dashboard.js, vendor/ (Bootstrap, htmx; see vendor/README.md)
    templates/                    # Dashboard Jinja templates (no inline script or CDN URLs)

alembic/versions/
  001_initial_public_schema.py    # Users, tenants, api_keys, devices, sync tables
  002_add_stripe_customer_id.py   # stripe_customer_id on tenants
  003_add_response_json_to_sync_idempotency.py  # Idempotency response caching
  004_remove_billing_metering_and_devices.py     # Drops the billing, metering and device tables and columns
  005_drop_deleted_tenants_purge_due_at.py       # Drops deleted_tenants.purge_due_at (operator sets the grace period)
  006_add_user_token_version.py   # users.token_version (session revocation)
  007_lowercase_user_emails.py    # Lowercases users.email; refuses on case-only duplicates

tests/
  conftest.py                     # Production app with the limiter off, fixtures (mocked DB)
  test_account.py                 # Account GET, PATCH and export responses
  test_auth.py                    # Auth + JWT tests, session revocation, same-origin rule
  test_identity.py                # Identity service, lowercase email, registration gate
  test_cli.py                     # CLI command tests
  test_health.py                  # Health endpoint tests
  test_schemas.py                 # Pydantic validation tests
  test_search.py                  # Search endpoint tests
  test_sync.py                    # Sync push/pull/status + idempotency tests
  test_client.py                  # Client SDK tests
  test_dashboard.py               # Dashboard routes, CSRF, API key creation
  test_startup_warning.py         # Startup configuration warnings
  test_proxy_headers.py           # TRUSTED_PROXY_IPS parsing and forwarded-header trust
  test_security_headers.py        # Response policy across response classes, HSTS, docs policy
  test_static_assets.py           # Vendored dashboard assets, integrity, licenses
  test_configure_tailscale_https.py  # Tailscale Serve helper (stub tailscale/curl)

scripts/
  migration_smoke.py              # Seeded upgrade/downgrade proof for migrations (CI migration-smoke)
  configure-tailscale-https.sh    # Tailscale Serve HTTPS for a homeserver (docs/deployment.md)
```

## Development

```bash
uv sync --extra dev               # Install dependencies (server + test tooling)
uv run pytest                     # Run all tests (no PostgreSQL needed; DB is mocked)
uv run pytest -x -q               # Stop on first failure, quiet
uv run ruff check .               # Lint
uv run mypy src/valt/             # Type check (strict)
```

Migrations need a real PostgreSQL: point `DATABASE_URL` at one and run `uv run alembic upgrade head`. To prove a migration's upgrade and downgrade, point `DATABASE_URL` at a disposable, empty database and run `uv run python scripts/migration_smoke.py` (CI's `migration-smoke` job does this).

## Commit Conventions

- **Conventional Commits:** `feat(client): add iter_pull generator`, `fix(sync): handle stale cursor`, `docs: clarify cursor semantics`. Present tense, imperative mood, small descriptive scope.
- **Atomic commits:** one logical change per commit.
- **Before committing:** tests pass (`uv run pytest -x -q`), and ruff and mypy are clean on the files you changed.
- **Branches:** one branch per change; do not stack unrelated work on an existing branch.

## Coding Conventions

- **SQL in routers:** Raw SQL via `sqlalchemy.text()` with f-string schema interpolation. Schema names are validated at creation (`[a-z][a-z0-9_]{0,62}`) so f-string interpolation is safe.
- **Advisory locks:** `pg_advisory_xact_lock` with SHA-256(tenant_id) for sync push serialization.
- **Content addressing:** Entries are deduped by (producer, source_id) + content_hash (SHA-256).
- **Test pattern:** Mock DB sessions with `AsyncMock`, override FastAPI dependencies. Tests never require PostgreSQL.
- **Middleware order (outermost first):** trusted proxy headers (only when `TRUSTED_PROXY_IPS` is set) > security headers > RequestID > RateLimit > CORS > PushBodyLimit. `build_asgi_app()` in `main.py` adds the first two around the FastAPI app; `main:app` is the wrapped app.

## Fixture and Content Hygiene

Committed tests, fixtures, examples, docs and comments use abstract placeholder data only: `user@example.test`, `example.com`, `valt.example.lan`, producer `example`, source IDs like `pd-1`. Never commit real hostnames, IP addresses, personal paths, account IDs, API keys, issue-tracker IDs from private work, or customer names. Before committing, scan changed text for anything that came from a real deployment and replace it with a placeholder that describes its role.

## Documentation

| Document | Path | Description |
|----------|------|-------------|
| API Reference | `docs/api-reference.md` | Full endpoint docs with examples |
| Design Spec | `docs/design-spec.md` | Architecture decisions |
| Client SDK Design | `docs/sdk/design-client-sdk.md` | Python SDK architecture |
| Deployment | `docs/deployment.md` | Docker Compose, reverse proxy, Tailscale, backups |
