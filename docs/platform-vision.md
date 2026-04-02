# Valt Platform Vision

**Last Updated:** 2026-04-02

---

## The Idea

Valt is a cloud sync platform for CLI tools. Any CLI tool that stores data locally can add cloud sync by integrating with Valt's API: push entries up, pull them down on another machine, search across them.

The platform is intentionally simple. It stores **entries**, which are generic records with an open `kind` field, free-form content (typically JSON), and optional JSONB metadata. The platform does not know or care what the data represents. A task, a config file, a conversation transcript, a calendar event -- they're all just entries.

---

## Why This Matters

CLI tools in the AI/developer ecosystem share the same infrastructure problem:

| Tool | Data | Current sync approach | Problem |
|------|------|----------------------|---------|
| **bloon** | Task database | Dropbox symlinks | Fragile, no search, no API |
| **contextify** | Conversation transcripts | Contextify Cloud | Custom-built, not reusable |
| **gcal** | Calendar cache | Local only | No cross-device access |
| **administration** | AI agent config | Git repo | Requires manual pull, no search |

Each tool currently solves data availability with ad-hoc approaches. The underlying need is the same: a reliable backend with push/pull sync, search, and access control.

Valt is that backend.

---

## Design Principles

1. **The sync protocol is generic.** The `kind` field is an open string. The API never validates what kind of data you're syncing. Tool-specific structure goes in `metadata` (JSONB), not in the core schema.

2. **Schema-per-tenant isolation.** Each account gets a dedicated PostgreSQL schema. Your data cannot leak to other tenants, even via SQL bugs.

3. **API keys are tool-agnostic.** The `vlt_<key_id>_<secret>` format does not assume which tool is calling. One account can have multiple API keys for multiple tools.

4. **Self-hostable.** Docker Compose, runs on a home server, a VPS, or any server. The hosted service at valt.example.com uses the same stack.

5. **One person, justified complexity.** Valt is built and operated by a solo developer. Every feature must earn its maintenance cost.

---

## Business Model

### Hosted service (valt.example.com)
- Free tier: 1,000 entries, 3 kinds, 1 API key, 30-day retention
- Pro ($9/mo): 100K entries, unlimited kinds, 5 keys, 1-year retention
- Team ($29/mo): unlimited entries, 25 keys, 10 members, unlimited retention
- Stripe for billing, self-serve signup

### Self-hosted
- Docker Compose, free, no license required
- For users who want full control or have compliance requirements
- Same codebase as hosted, `SELF_HOSTED=true` disables billing

---

## First Customer: bloon

bloon is a task management CLI. Its database (bloon.db, SQLite) currently lives in Dropbox with ad-hoc sync. Migrating bloon to Valt:

- Validates the sync protocol with real data
- Proves the API is tool-agnostic (bloon entries use `kind: "task"`)
- Enables offering "bloon cloud" as a paid feature
- Removes the Dropbox dependency

bloon integration: `bloon cloud push` / `bloon cloud pull` / `bloon cloud status`, backed by Valt's API.

---

## Generalization Path

After bloon:
1. **contextify** - Contextify Cloud could use Valt as its backend layer, adding Contextify-specific views on top
2. **gcal** - Calendar cache sync across machines
3. **administration** - Agent config and session data, accessible remotely
4. **External tools** - Any developer with a CLI tool that needs sync can sign up at valt.example.com

---

## Technical Foundation

Valt uses patterns proven in Contextify Cloud (which has been running in production since February 2026):

- Schema-per-tenant PostgreSQL isolation
- Split API key auth (key_id for lookup, bcrypt hash of secret for verification)
- Cursor-based incremental sync with idempotency
- Stripe billing with checkout/portal/webhook lifecycle
- Jinja2 + htmx dashboard
- Docker Compose deployment
- Alembic migrations
- GDPR compliance (deletion lifecycle, data export)

These patterns are battle-tested. Valt re-implements them cleanly rather than forking the Contextify Cloud codebase.

---

## Related

- **Design spec:** `docs/design-spec.md`
- **bloon migration plan:** `docs/bloon-migration.md`
- **Contextify Cloud:** `~/code/example Cloud/` (the production system that proved these patterns)
- **Original platform vision:** `~/code/example`
