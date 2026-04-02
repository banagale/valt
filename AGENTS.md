# Valt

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
- **Auth:** API key (`vlt_<key_id>_<secret>`)
- **Deployment:** Docker Compose (self-hosted on home server via Tailscale, or any server)

## Design Principles

1. **Keep the sync protocol generic.** The `kind` field is an open string. Never add tool-specific types to the core API. Tool-specific metadata goes in `metadata` (JSONB).
2. **Tenant provisioning is tool-agnostic.** Configuration, retention, and billing must not have tool-specific fields in the base model.
3. **Don't couple dashboards to specific data shapes.** Tool-specific visualizations belong in extensions, not the core.
4. **Homeserver deployment stays generic.** Docker Compose must work regardless of which tool's data is being hosted.
5. **One person, justified complexity.** This is a solo operation. Every abstraction must earn its keep.

## Core API Surface

```
POST /api/v1/sync/push       -- push entries (generic, kind field is open string)
GET  /api/v1/sync/pull        -- pull entries (cursor-based, incremental)
GET  /api/v1/sync/status      -- sync status, entry counts, device info
GET  /api/v1/search           -- full-text search across tenant entries
POST /api/v1/tenants          -- tenant provisioning
POST /api/v1/auth/keys        -- API key management
GET  /api/v1/health           -- health check
```

## CLI Commands (planned)

```
valt push          -- push local data to server
valt pull          -- pull remote data to local
valt status        -- sync status
valt init          -- configure connection to a valt server
valt search        -- search across synced data
```

## Development

```bash
uv sync --extra dev
uv run pytest
uvx ruff check .
uv run mypy src/valt/
```

## Toolchain

- **Python:** 3.13+ (required)
- **Package manager:** uv 0.11+
- **Linting:** ruff (blocking)
- **Type checking:** mypy strict (blocking)
- **Testing:** pytest

## Related

- **Contextify Cloud:** `~/code/example Cloud/` (the source codebase)
- **Platform vision:** `docs/platform-vision.md` (original design intent)
- **Extraction plan:** `docs/extraction-plan.md` (what to extract and how)
- **Bloon migration:** `docs/bloon-migration.md` (first customer requirements)
- **Domain:** valt.example.com (not yet registered)
