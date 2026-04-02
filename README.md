# Valt

Cloud sync platform for CLI tools. Push, pull, and search your data across devices.

## What is Valt?

Valt is a self-hostable backend service that gives any CLI tool reliable cloud sync. Instead of ad-hoc solutions like Dropbox symlinks or git repos, your tool gets a proper API: push entries up, pull them down, search across them.

- **Generic sync protocol:** cursor-based push/pull with open `kind` field
- **Schema-per-tenant isolation:** each tool/user gets their own PostgreSQL schema
- **API key auth:** simple `vlt_<id>_<secret>` keys, no OAuth complexity
- **Full-text search:** search across all your synced data
- **Self-hostable:** Docker Compose, runs anywhere

## Quick Start

```bash
pip install valt

valt init               # Configure your server connection
valt push               # Push local data
valt pull               # Pull remote data
valt status             # Check sync status
valt search "query"     # Search your data
```

## Hosted Service

Sign up at [valt.example.com](https://valt.example.com) for a managed instance. Free tier available.

## Self-Hosting

```bash
git clone https://github.com/banagale/valt.git
cd valt
cp .env.example .env    # Edit with your settings
docker compose up -d
```

## API

```
POST /api/v1/sync/push       Push entries
GET  /api/v1/sync/pull        Pull entries (cursor-based)
GET  /api/v1/sync/status      Sync status
GET  /api/v1/search           Full-text search
POST /api/v1/auth/register    Create account
POST /api/v1/auth/api-keys    Generate API key
GET  /api/v1/health           Health check
```

## License

MIT
