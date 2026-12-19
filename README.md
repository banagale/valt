# Valt

Self-hostable sync server, Python SDK and CLI for command-line tools. Push, pull, and search your data across machines.

## What it does

Valt gives any CLI tool that keeps local data (SQLite, JSON, config files) a proper sync backend instead of Dropbox symlinks or a git repo. A tool pushes *entries* up, pulls them down on another machine with a cursor, and can search across them.

- **Server:** FastAPI + PostgreSQL, run with Docker Compose. Each user gets an isolated PostgreSQL schema.
- **Protocol:** generic and idempotent. An entry is `(producer, kind, source_id, content)`; the server assigns a monotonically increasing `change_seq` that clients use as their pull cursor.
- **Client:** a Python SDK (`valt.client`) for tools to import, and a small `valt` CLI for setup, scripting and debugging.

[Bloon](https://github.com/banagale/bloon), a command-line task manager, is an example client: it uses Valt to sync its tasks across machines.

## Install

The client (SDK and CLI) needs Python 3.13+ and [uv](https://docs.astral.sh/uv/):

```bash
uv tool install valt-sync
# or, from a clone
git clone https://github.com/banagale/valt && cd valt && uv tool install .
```

On PyPI the package is `valt-sync`; the command it installs and the Python package it provides are both `valt`. To use the SDK from another project, add it as a dependency: `uv add valt-sync`. The base install pulls in only httpx, pydantic, click and rich; the server dependencies live in the `server` extra.

## Run a server

The server runs from a source checkout (`git clone`), with Docker Compose or directly (see [Development](#development)). Neither PyPI distribution is a supported way to deploy it:

- The **wheel**, which `uv tool install valt-sync` and `uv add valt-sync` install, contains the client SDK, the CLI and the server's Python package (code, templates and static assets). It does not contain the Alembic migrations, so it cannot create or upgrade a database.
- The **sdist** contains the source tree, the Alembic migrations and `alembic.ini`, but not `docker-compose.yml`, the `Dockerfile`, the entrypoint or the example `.env` files.

```bash
git clone https://github.com/banagale/valt && cd valt
cp .env.example .env
# Edit .env: set DB_PASSWORD (openssl rand -hex 24) and API_SECRET_KEY (openssl rand -hex 32)
docker compose up -d
curl http://localhost:8443/api/v1/health
```

The API listens on port 8443 (plain HTTP; put a reverse proxy or Tailscale in front for TLS). Migrations run automatically on startup. By default the port binds to `127.0.0.1`; set `HOST_BIND=0.0.0.0` in `.env` to reach it from other machines on a trusted network, and `SESSION_COOKIE_SECURE=false` if the dashboard is served over plain HTTP.

Then create an account and an API key:

1. Open `http://localhost:8443/cloud/register` and create an account. Registration is open until the first account exists and then closes itself; set `REGISTRATION_ENABLED=true` to allow more accounts.
2. Open `http://localhost:8443/cloud/settings`, create an API key, and copy it. It is shown once and starts with `vlt_`.
3. Run `valt init --server http://localhost:8443 --key vlt_...` on each client machine, with the URL that machine reaches the server at.

See [docs/deployment.md](https://github.com/banagale/valt/blob/main/docs/deployment.md) for production setup with a reverse proxy, Tailscale, backups and migrations.

## Usage

`valt init` writes the server URL and API key to `~/.config/valt/config.json` (honors `XDG_CONFIG_HOME`, mode 0600). Every other command reads that file. A config without a server URL fails with a message saying how to set one.

All commands accept `-h` / `--help`.

### valt init

```
valt init [--server URL] [--key KEY]
```

Validates the server (`/api/v1/health`) and the key (`/api/v1/sync/status`), then saves the config. If a flag is omitted, setup reads the corresponding environment variable (`VALT_BASE_URL` for `--server`, `VALT_API_KEY` for `--key`). Setup prompts for any missing value and hides input at the key prompt.
For HTTP URLs with a non-loopback host, `valt init` warns before sending the API key.

```bash
valt init --server https://valt.example.com --key vlt_...
```

### valt push

```
valt push --file PATH [--json-output]
```

Pushes entries from a JSON array or a JSONL file. Each entry needs `producer`, `kind`, `source_id` and `content` (a string); `metadata` (object), `schema_version` (int, default 1) and `is_deleted` (bool) are optional. Pushing an entry with the same `producer` + `source_id` updates it when its content, `kind`, `metadata` or `schema_version` differs (or when it was deleted), and skips it when all of them match. The whole file is one batch: it is applied completely or not at all, within the server's [push limits](https://github.com/banagale/valt/blob/main/docs/api-reference.md#post-apiv1syncpush) (1,000 entries by default).

To delete an entry, push it again with `"is_deleted": true` (content is still required). It stays in pulls as a tombstone so other machines can apply the delete, and drops out of `valt status` counts and search.

Progress messages go to stderr, so `--json-output` (alias `--json`) prints only the JSON result.

```bash
echo '{"producer": "example", "kind": "note", "source_id": "pd-1", "content": "hello"}' > entries.jsonl
valt push --file entries.jsonl
# Done. Created: 1, Updated: 0, Skipped: 0, Deleted: 0
```

### valt pull

```
valt pull [--producer NAME] [--kind KIND] [--cursor N] [--limit N] [--all] [--out PATH] [--json-output]
```

Prints entries with `change_seq` greater than `--cursor` (default 0) as a JSON array, up to `--limit` (1–1000, default 100). `--all` follows `has_more` through every page, `--limit` entries per request, and prints all entries as one array in pull order; a later entry for the same `(producer, source_id)` supersedes an earlier one. If any page fails, it exits `1` and writes nothing. Tombstones are included with `is_deleted: true`. The next cursor and `has_more` go to stderr, so stdout stays valid JSON; `--json-output` (alias `--json`) instead prints one object, `{"entries": [...], "next_cursor": N, "has_more": false}`, which is easier to script. `--out` writes the output to a file.

The cursor is the tenant-wide `change_seq`, so it has gaps when you filter by producer or kind; always continue from the `next_cursor` the server returned.

With `--all`, a rate-limited page is retried up to five times when the server supplies a `Retry-After` of 1–30 seconds. If the cursor is ahead of the server, the CLI reports an error and points to `valt pull --all --cursor 0`. After a backup restore, follow the client reset steps in the [restore procedure](docs/deployment.md#restore).

```bash
valt pull --producer example --cursor 0 --limit 500 --out entries.json
# Full resync: every entry, across as many pages as it takes
valt pull --all --cursor 0 --out entries.json
# Incremental: fetch only what changed since the cursor a previous pull returned
valt pull --producer example --cursor 42 --json > changes.json   # read .next_cursor for the next run
```

### valt status

```
valt status [--json-output]
```

Shows live (non-deleted) entry counts in total and by producer and kind, and the highest `change_seq`.

### valt search

```
valt search QUERY [--producer NAME] [--kind KIND] [--limit N] [--json-output]
```

Full-text search (PostgreSQL) across the tenant's live entries, ranked by relevance. Every word must match; words are stemmed (`tomatoes` matches `tomato`), common stopwords are ignored, and quotes, `OR` and `-term` have no special meaning. `--limit` accepts 1–200 and defaults to 20. The human view shows `producer / kind / source_id` and a highlighted snippet for each hit; `--json-output` returns `{"results": [...], "total": N}`.

```bash
valt search "indexing" --producer example --json-output
```

## Using the SDK

```python
from valt.client import Valt, Entry

with Valt(api_key="vlt_...", base_url="https://valt.example.com") as client:
    client.sync.push(entries=[Entry(producer="example", kind="note", source_id="pd-1", content="hello")])
    page = client.sync.pull(cursor=0, limit=100, producers=["example"])
    for entry in page.entries:
        print(entry.change_seq, entry.source_id)
```

There is no default server: pass `base_url` explicitly. `Valt.from_config()` reads the file `valt init` writes; `Valt.from_env()` reads `VALT_API_KEY` and `VALT_BASE_URL` (both required). A missing URL raises `ValtError` saying how to set one. `client.sync.iter_pull()` pages through everything, and `FileCursorStore` persists a cursor between runs. See [docs/sdk/design-client-sdk.md](https://github.com/banagale/valt/blob/main/docs/sdk/design-client-sdk.md) for the design.

## API

Full documentation: [docs/api-reference.md](https://github.com/banagale/valt/blob/main/docs/api-reference.md).

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/api/v1/health` | None | Server health check |
| POST | `/api/v1/auth/register` | None | Create account; returns a session token |
| POST | `/api/v1/auth/login` | None | Log in; returns a session token and sets the session cookie |
| POST | `/api/v1/auth/api-keys` | JWT | Create API key |
| GET | `/api/v1/auth/api-keys` | JWT | List API keys |
| DELETE | `/api/v1/auth/api-keys/{id}` | JWT | Revoke API key |
| POST | `/api/v1/sync/push` | API key | Push entries (batch, idempotent) |
| GET | `/api/v1/sync/pull` | API key | Pull entries (cursor-based) |
| GET | `/api/v1/sync/status` | API key | Sync stats |
| GET | `/api/v1/search` | API key | Full-text search |
| GET | `/api/v1/account` | JWT | Account info |
| PATCH | `/api/v1/account` | JWT | Update email or password |
| DELETE | `/api/v1/account` | JWT | Deactivate the account and request operator purge |
| GET | `/api/v1/account/export` | JWT | Account and tenant metadata as JSON |

"JWT" routes take the session token as an `Authorization: Bearer` header or the session cookie; cookie requests that change state must pass a same-origin check. See [Authentication](https://github.com/banagale/valt/blob/main/docs/api-reference.md#authentication).

The web dashboard lives under `/cloud/` (`/cloud/login`, `/cloud/register`, `/cloud/settings`); `/` redirects to the login page.

The container runs as an unprivileged `valt` user. Every response carries a strict Content-Security-Policy and related headers; the dashboard serves its Bootstrap and htmx copies itself and needs no third-party network access. See [Container and Response Security](https://github.com/banagale/valt/blob/main/docs/deployment.md#container-and-response-security).

## Configuration

Server settings come from environment variables; with Docker Compose, set them in `.env` (copy `.env.example`).

| Variable | Compose default | Description |
|----------|-----------------|-------------|
| `DB_PASSWORD` | (required) | PostgreSQL password for the `valt` user; compose refuses to start without it. Generate with `openssl rand -hex 24`. |
| `API_SECRET_KEY` | (required) | JWT signing secret, 32+ characters. The server refuses to start when it is empty, short, or a known placeholder. Generate with `openssl rand -hex 32`. |
| `REGISTRATION_ENABLED` | `false` | Sign-up is open until the first account exists, then closed. `true` keeps it open. |
| `HOST_BIND` | `127.0.0.1` | Host interface for the 8443 port mapping. |
| `SESSION_COOKIE_SECURE` | `true` | Set `false` when the dashboard is served over plain HTTP. |
| `ALLOWED_ORIGINS` | (empty) | Comma-separated browser origins trusted for CORS and the same-origin check. Behind an HTTPS proxy, list the public `https://` origin. |
| `TRUSTED_PROXY_IPS` | (empty) | Comma-separated proxy addresses or CIDR networks whose `X-Forwarded-For` and `X-Forwarded-Proto` are honoured; empty trusts no one, and `*` or a malformed entry stops startup. Run the [peer check](https://github.com/banagale/valt/blob/main/docs/deployment.md#4-proxy-trust-trusted_proxy_ips) before setting it. |
| `ENABLE_DOCS` | `false` | Expose `/docs` and `/redoc`. |
| `LOG_LEVEL` | `info` | debug, info, warning, error, critical. |
| `JWT_TOKEN_EXPIRE_HOURS` | `24` | Session token and cookie lifetime, in hours. |
| `SYNC_MAX_REQUEST_BYTES`, `SYNC_MAX_BATCH_SIZE`, `SYNC_MAX_CONTENT_BYTES`, `SYNC_MAX_METADATA_BYTES` | `10485760`, `1000`, `1048576`, `65536` | Push limits: raw body bytes, entries per push, content bytes and metadata bytes per entry. |
| `ERROR_MONITORING_ENABLED`, `SENTRY_DSN` | `false`, (empty) | Optional Sentry error tracking. |

Upgrading an existing install? Several settings were removed or renamed; see [Upgrading](https://github.com/banagale/valt/blob/main/docs/deployment.md#upgrading).

## Development

```bash
uv sync --extra dev     # Install server, client and test dependencies
uv run pytest           # Run tests (no PostgreSQL needed; the DB is mocked)
uv run ruff check .     # Lint
uv run mypy src/valt/   # Type check
```

To run the server outside Docker, copy `.env.source.example` to `.env` (not `.env.example`, which holds Compose-only keys the server refuses), set `DATABASE_URL` to a PostgreSQL you control and `API_SECRET_KEY` (`openssl rand -hex 32`), then from the same directory:

```bash
uv run alembic upgrade head
uv run uvicorn valt.server.main:app --reload --port 8443 --no-proxy-headers
```

See [CONTRIBUTING.md](https://github.com/banagale/valt/blob/main/CONTRIBUTING.md) to contribute. Report security issues as described in [SECURITY.md](https://github.com/banagale/valt/blob/main/SECURITY.md).

## About

Built by the team behind [Contextify](https://contextify.sh), we build tools that give AI agents context; Valt is the sync layer that keeps a tool's local state on every machine you work from.

## License

[Functional Source License 1.1, MIT future license](https://github.com/banagale/valt/blob/main/LICENSE.md) (FSL-1.1-MIT). You may use, modify and self-host Valt for any purpose except offering it, or a product built from it, as a competing commercial product or service. Each release becomes available under the MIT license two years after it is published.
