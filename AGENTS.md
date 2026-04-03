# Valt

**File note:** `CLAUDE.md` is a symlink to this file (`AGENTS.md`). Always edit `AGENTS.md` directly.

Valt is a generic cloud sync platform for CLI AI tools. It provides push/pull data synchronization, API key auth, schema-per-tenant isolation, and full-text search as a self-hostable backend service.

## What This Is

Valt is extracted from Contextify Cloud (`~/code/example Cloud/`), which was built as the sync backend for the Contextify macOS app. The architecture was deliberately kept generic: open `kind` strings, schema-per-tenant isolation, tool-agnostic API key auth, cursor-based sync. Valt is the standalone product that makes this infrastructure available to any CLI tool.

**Relationship to Contextify Cloud:** Extracted from, not a fork. Contextify Cloud will eventually become a thin layer on top of Valt, adding Contextify-specific features (transcript models, conversation dashboards) while Valt handles the generic sync/storage/auth layer.

## First Customer

**bloon** (task management CLI) is the first non-Contextify tool to use Valt. bloon.db currently syncs via Dropbox. Migrating bloon to Valt validates the abstraction before external release.

## Architecture

- **Stack:** Python 3.13+, FastAPI, PostgreSQL, Docker Compose, uv
- **Sync protocol:** Cursor-based, idempotent, content-addressed push/pull
- **Isolation:** Schema-per-tenant in PostgreSQL
- **Auth:** API key (`vlt_<key_id>_<secret>`) for sync, JWT httponly cookie for dashboard
- **Deployment:** Docker Compose (self-hosted on home server via Tailscale, or any server)

## Design Principles

1. **Keep the sync protocol generic.** The `kind` field is an open string. Never add tool-specific types to the core API. Tool-specific metadata goes in `metadata` (JSONB).
2. **Tenant provisioning is tool-agnostic.** Configuration, retention, and billing must not have tool-specific fields in the base model.
3. **Don't couple dashboards to specific data shapes.** Tool-specific visualizations belong in extensions, not the core.
4. **Homeserver deployment stays generic.** Docker Compose must work regardless of which tool's data is being hosted.
5. **One person, justified complexity.** This is a solo operation. Every abstraction must earn its keep.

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
valt push          -- push entries from JSON/JSONL file
valt pull          -- pull entries (cursor, producer/kind filters)
valt status        -- sync status table
valt search        -- full-text search
```

## File Structure

```
src/valt/
  __init__.py                     # Version
  cli.py                          # CLI entry point (Click + httpx)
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

scripts/
  backup.sh                       # pg_dump + GPG encryption
  restore.sh                      # GPG decrypt + pg_restore
  deploy.sh                       # SSH deployment with health check + rollback
  stripe_setup.py                 # Stripe product/price creation
```

## Development

```bash
uv sync --extra dev               # Install dependencies
uv run pytest                     # Run all tests (106 passing)
uv run pytest -x -q               # Stop on first failure, quiet
uv run ruff check .               # Lint (must pass)
uv run mypy src/valt/             # Type check (strict, must pass)
```

## Commit Strategy

**Commit proactively.** Do not ask permission to commit. Commit as part of completing work, the same way you'd save a file.

**Atomic commits.** One logical change per commit.
- Multiple related features? Multiple commits.
- Implementation has phases? Separate commit per phase.
- Before committing, inspect recent history (`git log --oneline -5`) and confirm the pending commit belongs with the current work.

**Conventional Commits format:** `feat(client): add iter_pull generator`, `fix(sync): handle stale cursor`, `docs: SDK design revision 2`
- Scope: small, descriptive; present tense, imperative mood
- If you discover uncommitted or unrelated work on the current branch, stop and call it out before continuing

**Branch discipline:**
- For issue work, create a dedicated branch (`git checkout -b vl-<id>-<slug>`) before making changes
- Do not stack unrelated work on an existing branch
- Merge completed slices before starting the next issue
- If a branch contains finished work, do not start new work on top of it

**Testing before commit:**
- All tests must pass (`uv run pytest -x -q`)
- Lint must pass (`uv run ruff check .` on changed files)
- Type check must pass (`uv run mypy` on changed files)

**No destructive git** without user approval: no `git restore`, `reset --hard`, `clean`, or force push.

## Coding Conventions

- **SQL in routers:** Raw SQL via `sqlalchemy.text()` with f-string schema interpolation. Schema names are validated at creation (`[a-z][a-z0-9_]{0,62}`) so f-string interpolation is safe.
- **Advisory locks:** `pg_advisory_xact_lock` with SHA-256(tenant_id) for sync push serialization.
- **Content addressing:** Entries are deduped by (producer, source_id) + content_hash (SHA-256).
- **Test pattern:** Mock DB sessions with `AsyncMock`, override FastAPI dependencies. Tests never require PostgreSQL.
- **Middleware order:** Security headers (outermost) > RequestID > RateLimit > CORS (innermost).

## Task Management

This project uses bloon for task tracking. Project prefix: `vl`.

```bash
bloon list -p valt                # List open tasks
bloon ready -p valt               # Tasks ready to work on
bloon add "title" -p valt         # Create a task
bloon done vl-<id>                # Mark complete
bloon show vl-<id>                # View task details
```

AI session commands: `/start` (orient), `/execute vl-<id>` (drive task), `/wrap` (end session).

## Documentation

| Document | Path | Description |
|----------|------|-------------|
| API Reference | `docs/api-reference.md` | Full endpoint docs with examples |
| Design Spec | `docs/design-spec.md` | Original architecture decisions |
| Platform Vision | `docs/platform-vision.md` | Why valt exists, product direction |
| Bloon Migration | `docs/bloon-migration.md` | First customer requirements |
| Deployment | `docs/deployment.md` | Docker Compose, homeserver setup |
| Progress | `progress.md` | Implementation status (27 steps complete) |

## Related Projects

- **Contextify Cloud:** `~/code/example Cloud/` (the source codebase)
- **Bloon:** `~/code/example` (first customer, task management CLI)
- **Domain:** valt.example.com (not yet registered)
