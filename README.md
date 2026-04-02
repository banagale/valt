# Valt

Cloud sync platform for CLI tools. Push, pull, and search your data across devices.

## What is Valt?

Valt is a self-hostable backend service that gives any CLI tool reliable cloud sync. Instead of ad-hoc solutions like Dropbox symlinks or git repos, your tool gets a proper API: push entries up, pull them down on another machine, and search across them. Each user gets their own isolated PostgreSQL schema. The sync protocol is generic, cursor-based, and idempotent. The first product built on Valt is bloon cloud, but any CLI tool that stores local data can use the platform.

## Quick Start

```bash
pip install valt

valt init                        # Configure server URL and API key
valt push --file entries.jsonl   # Push entries from a JSONL file
valt pull --out entries.jsonl    # Pull all entries to a file
valt status                      # Check sync status
valt search "query"              # Full-text search
```

## Hosted Service

Sign up at [valt.example.com](https://valt.example.com) for a managed instance. No setup required.

| Plan | Price | Entries | Producers | API Keys | Storage |
|------|-------|---------|-----------|----------|---------|
| Free | $0 | 1,000 | 2 | 1 | 50 MB |
| Pro | $9/mo | 500,000 | 10 | 5 | 5 GB |

## Self-Hosting

```bash
git clone https://github.com/banagale/valt.git
cd valt
cp .env.example .env    # Edit with your settings
docker compose up -d
```

The server starts on port 8000. Run migrations automatically on startup. See [docs/deployment.md](docs/deployment.md) for production setup with SSL and a reverse proxy.

## API Reference

Full documentation: [docs/api-reference.md](docs/api-reference.md)

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/v1/health` | None | Server health check |
| POST | `/api/v1/auth/register` | None | Create account |
| POST | `/api/v1/auth/login` | None | Login, get JWT cookie |
| POST | `/api/v1/auth/api-keys` | JWT | Create API key |
| GET | `/api/v1/auth/api-keys` | JWT | List API keys |
| DELETE | `/api/v1/auth/api-keys/{id}` | JWT | Revoke API key |
| POST | `/api/v1/sync/push` | API key | Push entries (batch, idempotent) |
| GET | `/api/v1/sync/pull` | API key | Pull entries (cursor-based) |
| GET | `/api/v1/sync/status` | API key | Sync stats and device list |
| GET | `/api/v1/search` | API key | Full-text search |
| GET | `/api/v1/account` | JWT | Get account info |
| PATCH | `/api/v1/account` | JWT | Update email or password |
| DELETE | `/api/v1/account` | JWT | Request account deletion |
| GET | `/api/v1/account/export` | JWT | GDPR data export |
| POST | `/api/v1/billing/checkout` | JWT | Create Stripe checkout session |
| POST | `/api/v1/billing/portal` | JWT | Create Stripe customer portal session |
| GET | `/api/v1/billing/subscription` | JWT | Current plan and usage |
| POST | `/api/v1/billing/webhook` | Stripe sig | Stripe webhook handler |

## CLI Reference

```
valt init
  --server URL         Server URL (default: https://valt.example.com)
  --key KEY            API key to configure

valt push
  --file PATH          JSONL or JSON file of entries to push
  --producer NAME      Override producer name
  --kind NAME          Override kind name

valt pull
  --out PATH           Output file path (JSONL)
  --kind KIND          Filter by kind
  --producer PRODUCER  Filter by producer
  --cursor N           Start from this change_seq (default: 0)

valt status            Print sync stats and device list

valt search QUERY
  --kind KIND          Filter by kind
  --limit N            Max results (default: 50)

valt keys list         List API keys
valt keys create NAME  Create a new API key with the given name
valt keys revoke ID    Revoke an API key by ID
```

## Configuration

Set these in `.env` (copy from `.env.example`):

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DB_PASSWORD` | Yes | `valt` | PostgreSQL password for the valt user |
| `API_SECRET_KEY` | Yes | | JWT signing secret (generate with `openssl rand -hex 32`) |
| `ENABLE_REGISTRATION` | No | `true` | Allow new user sign-ups |
| `ENABLE_DOCS` | No | `false` | Expose `/docs` and `/redoc` endpoints |
| `ALLOWED_ORIGINS` | No | | Comma-separated CORS origins |
| `LOG_LEVEL` | No | `info` | Log level: debug, info, warning, error |
| `LOG_FORMAT` | No | `text` | `text` for dev, `json` for production |
| `JWT_TOKEN_EXPIRE_HOURS` | No | `24` | JWT session duration |
| `STRIPE_SECRET_KEY` | No | | Stripe secret key (omit to disable billing) |
| `STRIPE_WEBHOOK_SECRET` | No | | Stripe webhook signing secret |
| `SELF_HOSTED` | No | `true` | Disables cloud-only billing features |
| `ERROR_MONITORING_ENABLED` | No | `false` | Enable Sentry error tracking |
| `SENTRY_DSN` | No | | Sentry DSN (requires `ERROR_MONITORING_ENABLED=true`) |
| `BACKUP_PASSPHRASE_FILE` | No | `/opt/valt/.backup-passphrase` | Path to GPG passphrase file for encrypted backups |

## Development

Valt uses [uv](https://docs.astral.sh/uv/) for package management.

```bash
uv sync                  # Install dependencies
uv run pytest            # Run tests
uv run ruff check .      # Lint
uv run ruff format .     # Format
```

Start a local dev server with a test database:

```bash
docker compose up -d postgres   # Start only the database
uv run uvicorn valt.server.main:app --reload
```

Run Alembic migrations:

```bash
uv run alembic upgrade head     # Apply all migrations
uv run alembic downgrade -1     # Roll back one migration
uv run alembic check            # Verify model/migration sync
```

## License

MIT
