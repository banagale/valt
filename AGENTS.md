# Valt

**File note:** `CLAUDE.md` is a symlink to this file (`AGENTS.md`). Edit `AGENTS.md` directly.

Contributor guide for humans and AI coding agents working in this repository.

Valt is a generic, self-hostable sync backend for CLI tools. It provides push/pull data synchronization, API key auth, schema-per-tenant isolation in PostgreSQL, and full-text search, plus a Python client SDK and a small `valt` CLI.

## Architecture

- **Stack:** Python 3.13+, FastAPI, PostgreSQL, Docker Compose, uv
- **Sync protocol:** Cursor-based, idempotent, content-addressed push/pull
- **Isolation:** Schema-per-tenant in PostgreSQL
- **Auth:** API key (`vlt_<key_id>_<secret>`) for sync and search; a PyJWT session token, sent as a Bearer header or the `valt_session` httponly cookie, for the dashboard, API key management and account routes
- **Deployment:** Docker Compose from a source checkout on any host (a home server on a private network, or a VPS behind a reverse proxy). The PyPI wheel carries the client and CLI, not the migrations.

## Design Principles

1. **Keep the sync protocol generic.** The `kind` field is an open string. Never add tool-specific types to the core API. Tool-specific metadata goes in `metadata` (JSONB).
2. **Tenant provisioning is tool-agnostic.** Configuration and retention must not have tool-specific fields in the base model.
3. **Don't couple dashboards to specific data shapes.** Tool-specific visualizations belong in extensions, not the core.
4. **Homeserver deployment stays generic.** Docker Compose must work regardless of which tool's data is being hosted.
5. **Justified complexity.** Every abstraction must earn its keep.

## Core API Surface

```
POST   /api/v1/sync/push              -- push entries (API key; idempotent with idempotency_key)
GET    /api/v1/sync/pull              -- pull entries (API key; cursor-based, incremental)
GET    /api/v1/sync/status            -- entry counts by producer and kind (API key)
GET    /api/v1/search                 -- full-text search across tenant entries (API key)
POST   /api/v1/auth/register          -- registration (first account, or REGISTRATION_ENABLED)
POST   /api/v1/auth/login             -- login (returns a session token and sets the cookie)
POST   /api/v1/auth/api-keys          -- create an API key (session)
GET    /api/v1/auth/api-keys          -- list API keys (session)
DELETE /api/v1/auth/api-keys/{id}     -- revoke an API key (session)
GET    /api/v1/account                -- profile (session)
PATCH  /api/v1/account                -- change email or password (session)
DELETE /api/v1/account                -- deactivate for operator purge (session)
GET    /api/v1/account/export         -- account and tenant metadata (session)
GET    /api/v1/health                 -- health check
```

Cookie-authenticated state changes and dashboard form posts must pass the same-origin (CSRF) check in `routers/auth.py`; Bearer-JWT requests are exempt.

See `docs/api-reference.md` for full endpoint documentation.

## CLI Commands

```
valt init          -- interactive setup (server URL + API key)
valt push          -- push entries from a JSON or JSONL file
valt pull          -- pull entries (cursor, producer/kind filters)
valt status        -- sync status
valt search        -- full-text search
```

The CLI is a thin layer over the client SDK in `src/valt/client/`. Run `valt <command> --help` for flags. README.md documents each command by hand; update it when a command's flags or behavior change.

Operator maintenance runs server-side, not through `valt`: `python -m valt.server.maintenance purge-deleted|prune-idempotency [--older-than 30d] [--dry-run]`.

## Repository Layout

```
src/valt/
  cli.py                 # valt CLI (Click + Rich), built on valt.client
  client/                # Python client SDK: Valt, services, models, exceptions, config, cursor store
  server/
    main.py              # App factory, middleware stack, served ASGI assembly (main:app)
    config.py            # Settings from environment variables and .env
    maintenance.py       # python -m valt.server.maintenance (purge-deleted, prune-idempotency)
    models.py, schemas.py, database.py
    middleware/          # API key and session auth, rate limit, push body limit, request ID, security headers
    routers/             # HTTP routes: sync, search, auth, account, dashboard, health
    services/            # identity, passwords, tenant provisioning, schema lookup, maintenance
    static/              # dashboard CSS/JS and vendored Bootstrap and htmx (see static/vendor/README.md)
    templates/           # dashboard Jinja templates (no inline script or CDN URLs)
alembic/versions/        # numbered migrations (001, 002, ...); each docstring says what it changes
tests/                   # one test_<area>.py per module or router; conftest.py builds the app with a mocked DB
scripts/                 # migration_smoke.py (CI migration check), configure-tailscale-https.sh
docs/                    # API reference, deployment guide, design spec, SDK design
```

Tests named `*_postgres.py` need a real PostgreSQL (`VALT_TEST_DATABASE_URL`) and are skipped without one.

## Development

```bash
uv sync --extra dev               # Install dependencies (server + test tooling)
uv run pytest                     # Run all tests (no PostgreSQL needed; DB is mocked)
uv run pytest -x -q               # Stop on first failure, quiet
uv run ruff check .               # Lint
uv run ruff format --check .      # Formatting (CI checks it)
uv run mypy src/valt/             # Type check (strict)
```

Migrations need a real PostgreSQL: point `DATABASE_URL` at one and run `uv run alembic upgrade head`. To prove a migration's upgrade and downgrade, point `DATABASE_URL` at a disposable, empty database and run `uv run python scripts/migration_smoke.py` (CI's `migration-smoke` job does this).

## Commit Conventions

- **Conventional Commits:** `feat(client): add iter_pull generator`, `fix(sync): handle stale cursor`, `docs: clarify cursor semantics`. Present tense, imperative mood, small descriptive scope.
- **Atomic commits:** one logical change per commit.
- **Before committing:** tests pass (`uv run pytest -x -q`), `ruff check` and `ruff format --check` are clean, and mypy is clean on the files you changed.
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
| API Reference | `docs/api-reference.md` | Endpoints, authentication, CSRF rule, status codes, limits |
| Design Spec | `docs/design-spec.md` | Architecture and design decisions |
| Client SDK Design | `docs/sdk/design-client-sdk.md` | Python SDK architecture |
| Deployment | `docs/deployment.md` | Docker Compose, reverse proxy, Tailscale, backups, maintenance, upgrading |

Docs describe shipped behavior only; mark anything not built as not implemented. When a change alters an endpoint, setting, status code or CLI flag, update the README and these docs in the same change.
