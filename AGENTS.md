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
2. **Tenant provisioning is tool-agnostic.** Configuration, retention, and billing must not have tool-specific fields in the base model.
3. **Don't couple dashboards to specific data shapes.** Tool-specific visualizations belong in extensions, not the core.
4. **Homeserver deployment stays generic.** Docker Compose must work regardless of which tool's data is being hosted.
5. **Justified complexity.** Every abstraction must earn its keep.

## Core API Surface

```
POST /api/v1/sync/push       -- push entries (idempotent with idempotency_key)
GET  /api/v1/sync/pull        -- pull entries (cursor-based, incremental)
GET  /api/v1/sync/status      -- sync status, entry counts, device info
GET  /api/v1/search           -- full-text search across tenant entries
POST /api/v1/auth/register    -- user registration
POST /api/v1/auth/login       -- login (returns JWT cookie)
POST /api/v1/auth/api-keys    -- API key CRUD
GET  /api/v1/health           -- health check
POST /api/v1/billing/*        -- Stripe checkout, portal, webhook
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
    main.py                       # FastAPI app factory, middleware stack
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
    routers/
      sync.py                     # Push/pull/status (advisory lock, idempotency)
      search.py                   # PostgreSQL FTS
      auth.py                     # Register, login, API key management
      billing.py                  # Stripe integration
      account.py                  # Account settings, export, deletion
      dashboard.py                # Dashboard endpoints
      health.py                   # Health check
    services/
      tenant.py                   # Tenant provisioning
      tenant_schema.py            # Schema name lookup + validation
      plan_limits.py              # Plan limit enforcement (entries, producers, storage)
      billing_config.py           # Plan definitions (free/pro tiers)

alembic/versions/
  001_initial_public_schema.py    # Users, tenants, api_keys, devices, sync tables
  002_add_stripe_customer_id.py   # stripe_customer_id on tenants
  003_add_response_json_to_sync_idempotency.py  # Idempotency response caching

tests/
  conftest.py                     # Test app factory, fixtures (mocked DB)
  test_auth.py                    # Auth + JWT tests
  test_billing.py                 # Billing config + plan limit tests
  test_cli.py                     # CLI command tests
  test_health.py                  # Health endpoint tests
  test_schemas.py                 # Pydantic validation tests
  test_search.py                  # Search endpoint tests
  test_sync.py                    # Sync push/pull/status + idempotency tests
  test_client.py                  # Client SDK tests
  test_dashboard.py               # Dashboard routes, CSRF, API key creation
  test_plan_limits.py             # Plan limit enforcement
  test_startup_warning.py         # Startup configuration warnings
  test_template_sri.py            # Subresource integrity of CDN assets

scripts/
  backup.sh                       # pg_dump + GPG encryption
  restore.sh                      # GPG decrypt + pg_restore
  deploy.sh                       # SSH deployment with health check + rollback
  stripe_setup.py                 # Stripe product/price creation
  configure-tailscale-https.sh    # Optional Tailscale HTTPS front end
```

## Development

```bash
uv sync --extra dev               # Install dependencies (server + test tooling)
uv run pytest                     # Run all tests (no PostgreSQL needed; DB is mocked)
uv run pytest -x -q               # Stop on first failure, quiet
uv run ruff check .               # Lint
uv run mypy src/valt/             # Type check (strict)
```

Migrations need a real PostgreSQL: point `DATABASE_URL` at one and run `uv run alembic upgrade head`.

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
- **Middleware order:** Security headers (outermost) > RequestID > RateLimit > CORS (innermost).

## Fixture and Content Hygiene

Committed tests, fixtures, examples, docs and comments use abstract placeholder data only: `user@example.test`, `example.com`, `valt.example.lan`, producer `example`, source IDs like `pd-1`. Never commit real hostnames, IP addresses, personal paths, account IDs, API keys, issue-tracker IDs from private work, or customer names. Before committing, scan changed text for anything that came from a real deployment and replace it with a placeholder that describes its role.

## Documentation

| Document | Path | Description |
|----------|------|-------------|
| API Reference | `docs/api-reference.md` | Full endpoint docs with examples |
| Design Spec | `docs/design-spec.md` | Architecture decisions |
| Client SDK Design | `docs/sdk/design-client-sdk.md` | Python SDK architecture |
| Deployment | `docs/deployment.md` | Docker Compose, reverse proxy, Tailscale, backups |
