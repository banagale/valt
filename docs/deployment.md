# Valt Deployment Guide

This guide covers deploying Valt in production. Valt runs as two Docker containers: the API server and PostgreSQL.

The server is supported from a source checkout, either with Docker Compose (this guide) or run directly from the checkout (see the README's Development section). The PyPI wheel carries the client SDK, the CLI and the server's Python package, and its `server` extra installs the server's dependencies, but it does not include the Alembic migrations, so an installed wheel cannot set up or upgrade a database. The sdist includes the migrations but not the Compose files, `Dockerfile` or example `.env` files. Deploy from a git checkout.

---

## Prerequisites

- Docker and Docker Compose v2
- For public internet deployments: a domain name with DNS pointed at your server
  and a reverse proxy such as Caddy or nginx
- For private Tailscale deployments: MagicDNS plus Tailscale HTTPS certificates
  enabled for the tailnet
- At least 1 GB RAM and 10 GB disk

---

## Quick Start

For a local or private network setup:

```bash
git clone https://github.com/banagale/valt.git
cd valt
cp .env.example .env
```

Edit `.env` with your settings (at minimum, change `DB_PASSWORD` and `API_SECRET_KEY`):

```bash
# Generate a strong secret key
openssl rand -hex 32
```

Start the services:

```bash
docker compose up -d
```

The server starts at `http://localhost:8443`. The service is plain HTTP even
though the default port is `8443`; terminate HTTPS with Tailscale Serve or a
reverse proxy. Migrations run automatically on startup.

Verify it's running:

```bash
curl http://localhost:8443/api/v1/health
# {"status":"ok","version":"0.1.0"}
```

Open `http://localhost:8443/` in a browser: it redirects to the dashboard login
at `/cloud/login`. Register at `/cloud/register`. Registration is open until
the first account exists and then closes; set `REGISTRATION_ENABLED=true` to
add more accounts.

---

## Production Setup

### 1. Environment variables

Copy and edit `.env.example`:

```bash
cp .env.example .env
```

Key variables for production:

```bash
# Strong random secret for JWT signing
API_SECRET_KEY=<output of: openssl rand -hex 32>

# Database password (required)
DB_PASSWORD=<output of: openssl rand -hex 24>

# Registration closes once the first account exists. Set to true only
# while you add more accounts.
REGISTRATION_ENABLED=false

# Your public HTTPS origin, for CORS and the dashboard's CSRF check
# (comma-separated if multiple)
ALLOWED_ORIGINS=https://valt.example.com

# Disable API docs in production
ENABLE_DOCS=false
```

### 2. Start the stack

```bash
docker compose up -d
```

The base `docker-compose.yml` does not publish the database port, and binds the API to `127.0.0.1` unless you set `HOST_BIND`.

### 3. Reverse proxy with SSL

**Caddy (recommended, auto-TLS)**

Create a `Caddyfile`:

```
valt.example.com {
    reverse_proxy localhost:8443
}
```

Start Caddy:

```bash
caddy run --config Caddyfile
```

Caddy automatically provisions and renews TLS certificates from Let's Encrypt.

**nginx**

```nginx
server {
    listen 80;
    server_name valt.example.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    server_name valt.example.com;

    ssl_certificate /etc/letsencrypt/live/valt.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/valt.example.com/privkey.pem;

    location / {
        proxy_pass http://localhost:8443;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Use Certbot to obtain certificates: `certbot --nginx -d valt.example.com`

### 4. Proxy trust (`TRUSTED_PROXY_IPS`)

By default Valt trusts no forwarding headers. It uses the TCP peer's address
for rate limiting and the scheme of the connection it actually received
(plain `http`) for the dashboard's same-origin check and for HSTS. That is
always safe, and it is what you get with `TRUSTED_PROXY_IPS` empty.

**Header contract.** When the TCP peer is listed in `TRUSTED_PROXY_IPS`, Valt
honours exactly two headers from it:

| Header | Effect |
|---|---|
| `X-Forwarded-Proto` | Request scheme (`http` or `https`). With `https`, the same-origin check accepts the public `https://` origin without an `ALLOWED_ORIGINS` entry, and responses carry `Strict-Transport-Security`. |
| `X-Forwarded-For` | Client address used for rate limiting: the rightmost address that is not itself a trusted proxy. |

`X-Forwarded-Host`, `Forwarded` and `X-Real-IP` are ignored. The proxy must pass
the original `Host` header through (Caddy does by default; nginx needs
`proxy_set_header Host $host;` as above). The same headers from any other peer
are ignored.

`TRUSTED_PROXY_IPS` is a comma-separated list of IP addresses or CIDR networks,
for example `10.0.0.2` or `10.0.0.0/24`. A `*` or a malformed entry (including
a network with host bits set, such as `10.0.0.2/24`) stops the server at
startup with a message naming the setting. Valt starts uvicorn with
`--no-proxy-headers`, so this setting is the only place forwarding trust is
decided; uvicorn's `FORWARDED_ALLOW_IPS` has no effect.

**Peer check.** Trusting a peer only helps if the proxy is the only client that
can connect from that address. Inside Docker, connections to a published port
often arrive from the Docker network's gateway address whatever their real
origin, so the proxy and a LAN client can look identical. Before setting the
value, compare the peers Valt sees. The uvicorn access log prints the TCP peer
of every request:

```bash
# 1. A request through the proxy
curl -fsS https://valt.example.com/api/v1/health
# 2. A request that bypasses the proxy, from another machine if HOST_BIND
#    allows it, otherwise from the host itself
curl -fsS http://valt.example.lan:8443/api/v1/health
# 3. Compare the client addresses on the two access-log lines
docker compose logs --tail 5 api
#   INFO:  10.0.0.2:51234 - "GET /api/v1/health HTTP/1.1" 200 OK
```

- If the proxy's requests arrive from an address no other client uses, set
  `TRUSTED_PROXY_IPS` to that address (or its network, if it changes when the
  Docker network is recreated).
- If the addresses are the same, leave `TRUSTED_PROXY_IPS` empty and list the
  public `https://` origin in `ALLOWED_ORIGINS` instead. Dashboard login and
  API-key clients work as before; the only loss is the HSTS header, and the
  proxy already holds the only TLS endpoint.

Apply a change with `docker compose up -d --no-deps api`, then repeat the
request through the proxy and check that the access log now shows the real
client address and that `curl -sI https://valt.example.com/api/v1/health`
includes `strict-transport-security`.

---

## Container and Response Security

**Container user.** The API image runs as an unprivileged system user and
group named `valt`, not root. The application code and its virtualenv are
owned by root and read-only to that user, and the server writes nothing to
disk: all state is in PostgreSQL. The compose file also sets
`no-new-privileges`. Check it with:

```bash
docker compose exec api id -u    # non-zero
```

Migrations run as the same user in the entrypoint before the server starts;
they need only `DATABASE_URL`.

**Response headers.** Every response, including errors, redirects and static
files, carries:

| Header | Value |
|---|---|
| `Content-Security-Policy` | `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'` |
| `X-Content-Type-Options` | `nosniff` |
| `X-Frame-Options` | `DENY` |
| `Referrer-Policy` | `strict-origin-when-cross-origin` |
| `Strict-Transport-Security` | `max-age=31536000`, only when the request scheme is `https` (direct TLS, or `X-Forwarded-Proto: https` from a trusted proxy) |

The dashboard serves Bootstrap and htmx from `/static/vendor/` and has no
inline scripts, so it loads with no third-party network access. The API docs
pages (`/docs`, `/redoc`, only with `ENABLE_DOCS=true`) load Swagger UI and
ReDoc from jsDelivr and get their own, wider policy for that.

Responses that contain a newly created API key (dashboard key creation and
`POST /api/v1/auth/api-keys`) also carry `Cache-Control: no-store`.

If a proxy in front adds its own security headers, the browser applies both
sets; do not add a looser `Content-Security-Policy` there.

---

## Environment Variables Reference

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DB_PASSWORD` | Yes | | PostgreSQL password; compose refuses to start without it |
| `API_SECRET_KEY` | Yes | | JWT signing secret, 32+ characters; the server refuses to start when it is empty, short, or a known placeholder |
| `REGISTRATION_ENABLED` | No | `false` | Sign-up is open until the first account exists, then closed; `true` keeps it open |
| `ENABLE_DOCS` | No | `false` | Serve `/docs`, `/redoc` and `/openapi.json` |
| `ALLOWED_ORIGINS` | No | empty (compose); `http://localhost:3000` when unset outside compose | Browser origins trusted for CORS and the CSRF check on cookie-authenticated changes (comma-separated, exact match). Behind an HTTPS proxy, list the public `https://` origin |
| `TRUSTED_PROXY_IPS` | No | | Proxy addresses or CIDR networks whose `X-Forwarded-For` and `X-Forwarded-Proto` are honoured (comma-separated). Empty trusts no one. See [Proxy trust](#4-proxy-trust-trusted_proxy_ips) |
| `LOG_LEVEL` | No | `info` | `debug`, `info`, `warning`, `error` or `critical`; logs are plain text on stdout |
| `HOST_BIND` | No | `127.0.0.1` | Host interface for the 8443 port mapping (`0.0.0.0` to reach it from other machines) |
| `SESSION_COOKIE_SECURE` | No | `true` | Set `false` when the dashboard is served over plain HTTP |
| `DATABASE_URL` | No | built from `DB_PASSWORD` by compose; `postgresql+asyncpg://valt:valt@localhost:5432/valt` when unset outside compose | Set it yourself only when running outside Docker Compose |
| `JWT_TOKEN_EXPIRE_HOURS` | No | `24` | Session token and cookie lifetime, in hours |
| `SYNC_MAX_REQUEST_BYTES` | No | `10485760` (10 MiB) | Raw HTTP body bytes per push, including JSON envelope and escaping |
| `SYNC_MAX_BATCH_SIZE` | No | `1000` | Entries per push |
| `SYNC_MAX_CONTENT_BYTES` | No | `1048576` (1 MiB) | UTF-8 bytes of decoded content per entry |
| `SYNC_MAX_METADATA_BYTES` | No | `65536` (64 KiB) | UTF-8 bytes of compact JSON metadata per entry, without forced ASCII escaping. Null counts as zero bytes. |
| `ERROR_MONITORING_ENABLED` | No | `false` | Enable Sentry (needs `sentry-sdk` installed; see Monitoring) |
| `SENTRY_DSN` | No | | Sentry DSN |

`HOST_BIND` and `DB_PASSWORD` are read by `docker-compose.yml`, not by the
server. Settings are read once at startup; see the note on
[applying a change](#direct-lan-exposure-plain-http).

Outside Compose, the server and `alembic` read the same settings: environment
variables first, then a `.env` file in the working directory, then the
defaults above. Both refuse to start when that `.env` contains a key the server
does not know, so start a source install from `.env.source.example`, not the
Compose example `.env.example` (its `DB_PASSWORD` and `HOST_BIND` are Compose
keys). Run `alembic` from the directory that holds the server's `.env`, or it
migrates the default database instead.

The four sync limits accept positive integers and apply to `POST /api/v1/sync/push`. Valt returns `413` for a raw body over its limit and `422` for decoded validation failures, including U+0000 or an exceeded batch, content, or metadata limit. An optional reverse-proxy body limit also applies. If the proxy limit is smaller, it can reject a request before Valt receives it. See the [push API reference](api-reference.md#post-apiv1syncpush) for validation details and how pushes update an entry's kind.

---

## Backups

Back up before accepting real data and before every upgrade. All state lives
in the `db` service, so a logical dump is enough.

### Back up

Run this from the deployed checkout during a maintenance window. Pause any
maintenance jobs and direct database writers before running it, and keep them
paused until it finishes. Keep other backup, restore and deployment operations
out of this window. The script stops the API while it captures the summary
and dump from the same database state. It restarts the API if it was running
when the backup began, including on failure.

The script publishes each backup as a directory under `backups/`, with an
encrypted SQL dump and an encrypted summary containing the checkout's commit,
database migration revision and each tenant's entry count.

```bash
#!/usr/bin/env bash
set -euo pipefail
umask 077

passphrase=/path/to/backup-passphrase   # keep it off the database volume
mkdir -p backups
mkdir backups/.backup.lock
running_api=
cleanup() {
  local result=$?
  if [[ -n "$running_api" ]]; then
    docker compose start api || result=1
  fi
  rmdir backups/.backup.lock || result=1
  exit "$result"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

name="backups/valt_$(date -u +%Y%m%d_%H%M%S)_$$"
mkdir "$name.part"
commit=$(git rev-parse HEAD)

# Revision and per-tenant entry counts, one "label value..." line each.
summary() {
  docker compose exec -T db psql -X -U valt -d "$1" -v ON_ERROR_STOP=1 -tA -F ' ' \
    -c "SELECT 'revision', version_num FROM alembic_version" \
    -c "SELECT 'tenant', t.slug, (xpath('/row/n/text()',
        query_to_xml(format('SELECT count(*) AS n FROM %I.entries', t.schema_name), false, true, '')))[1]::text
        FROM tenants t ORDER BY t.slug"
}

running_api=$(docker compose ps --status running --quiet api)
docker compose stop api
{
  printf 'commit %s\n' "$commit"
  summary valt
} | gpg --symmetric --batch --passphrase-file "$passphrase" > "$name.part/summary.txt.gpg"

docker compose exec -T db pg_dump -U valt -d valt \
  | gzip \
  | gpg --symmetric --batch --passphrase-file "$passphrase" > "$name.part/dump.sql.gz.gpg"

if [[ -n "$running_api" ]]; then
  docker compose start api
  running_api=
fi

# Verify both files before publishing the pair with a directory rename.
gpg --decrypt --batch --quiet --passphrase-file "$passphrase" < "$name.part/summary.txt.gpg" > /dev/null
trailer=$(gpg --decrypt --batch --quiet --passphrase-file "$passphrase" < "$name.part/dump.sql.gz.gpg" \
  | gunzip | tail -n 5)
grep -q '^-- PostgreSQL database dump complete' <<< "$trailer"

mv "$name.part" "$name"
echo "backup ok: $name"
```

If the run fails before publishing, delete the incomplete `.part` directory.
If it is forcibly terminated, check the API and remove `backups/.backup.lock`
once you have confirmed the backup process has exited. Schedule the script
during a maintenance window, copy the entire backup directory off the server
and rehearse a restore regularly.

### Restore

A restore loads the dump into a fresh database and verifies it before swapping
it into service. The previous database stays available for rollback. After
losing the database volume, start with `docker compose up -d db` to create
an empty `valt` database for the swap to replace. Before restoring, pause
automatic sync on every client and keep it paused through the resync in
step 4. Pause direct database writers and maintenance jobs through the swap.

**1. Load and verify.** Run this script from the deployed checkout and pass the
backup directory, for example `./restore-check.sh backups/valt_20260101_030000_1234`.
The script stops the API so it releases connections and no clients write
during the restore. It stops on command, pipeline or SQL errors. The load runs
in a single transaction in the new database. If verification fails, the script
restarts the API against the original database if it was running. Successful
verification leaves the API stopped for the swap.

```bash
#!/usr/bin/env bash
set -euo pipefail
umask 077
backup=$1
passphrase=/path/to/backup-passphrase
mkdir -p backups
work=$(mktemp -d backups/.restore.XXXXXXXX)
running_api=
verified=false
cleanup() {
  local result=$?
  rm -rf -- "$work" || result=1
  if [[ -n "$running_api" && ( "$verified" == false || "$result" -ne 0 ) ]]; then
    docker compose start api || result=1
  fi
  exit "$result"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

# The same summary as the backup script.
summary() {
  docker compose exec -T db psql -X -U valt -d "$1" -v ON_ERROR_STOP=1 -tA -F ' ' \
    -c "SELECT 'revision', version_num FROM alembic_version" \
    -c "SELECT 'tenant', t.slug, (xpath('/row/n/text()',
        query_to_xml(format('SELECT count(*) AS n FROM %I.entries', t.schema_name), false, true, '')))[1]::text
        FROM tenants t ORDER BY t.slug"
}

gpg --decrypt --batch --quiet --passphrase-file "$passphrase" < "$backup/summary.txt.gpg" > "$work/summary"
commit=$(sed -n '1s/^commit //p' "$work/summary")
[[ "$commit" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]]
sed '1d' "$work/summary" > "$work/expected"

running_api=$(docker compose ps --status running --quiet api)
docker compose stop api
docker compose exec -T db psql -X -U valt -d postgres -v ON_ERROR_STOP=1 -c 'CREATE DATABASE valt_restore'
gpg --decrypt --batch --quiet --passphrase-file "$passphrase" < "$backup/dump.sql.gz.gpg" \
  | gunzip \
  | docker compose exec -T db psql -X -U valt -d valt_restore -v ON_ERROR_STOP=1 --single-transaction -q
summary valt_restore > "$work/actual"
diff -u "$work/expected" "$work/actual"
echo "restore ok: valt_restore matches $backup"
echo "backup commit: $commit"
verified=true
```

If the script fails, leave the live database in place. Read the error, drop
the disposable copy, and run the script again after fixing the cause:

```bash
docker compose exec -T db psql -X -U valt -d postgres -v ON_ERROR_STOP=1 -c 'DROP DATABASE IF EXISTS valt_restore'
```

`CREATE DATABASE` fails if `valt_restore` is left over from an earlier attempt.
Drop it the same way. Proceed to the swap only after the script reports
`restore ok` and exits successfully.

**2. Swap it in.** With the API still stopped, rename the current database
aside and the restored copy into its place, in one transaction:

```bash
docker compose exec -T db psql -X -U valt -d postgres -v ON_ERROR_STOP=1 --single-transaction \
  -c 'ALTER DATABASE valt RENAME TO valt_before_restore' \
  -c 'ALTER DATABASE valt_restore RENAME TO valt'
```

**3. Start the matching application revision.** Set `backup_commit` to the
commit printed by the successful restore check. Check it out so the server's
newest migration matches the restored database, then start the API:

```bash
git checkout "$backup_commit"
docker compose up -d --build --no-deps api
docker compose logs api | grep -i -E 'migration|error'
curl -fsS http://localhost:8443/api/v1/health
```

Switch back to your branch (`git switch main`) before the next upgrade.
Starting a newer checkout instead upgrades the restored database to that
checkout's migrations on startup. Do that only when the backup is the starting
point for an upgrade.

**4. Resync every client.** Keep automatic sync paused until each client
has reconciled pending local changes with the restored server. Rebuild each
local replica from cursor 0, including every filtered feed, and replace all
saved cursors with the corresponding `next_cursor` from the rebuilt feeds.
For the CLI use `valt pull --all --cursor 0 --json` with the feed's original
`--producer` and `--kind` filters to fetch both the entries and the new cursor.
Verify the rebuilt replica before resuming normal sync.

On servers with stale-cursor detection, a saved cursor ahead of the tenant's
current maximum returns HTTP `409` with `stale_cursor`. Clients still need the
full reset after every restore. Once new writes advance the server to or past
an old cursor, that check cannot detect divergence or changes the client missed.

**5. Clean up.** Once clients sync correctly, drop the previous database:

```bash
docker compose exec -T db psql -X -U valt -d postgres -v ON_ERROR_STOP=1 -c 'DROP DATABASE valt_before_restore'
```

---

## Account deletion and maintenance

An account deletion request disables the user, every tenant they own, and all
associated API keys immediately. The account email stays reserved during the
grace period. Run maintenance from the deployed checkout with the database
configuration used by the API. The server does not schedule these commands.

```bash
docker compose exec -T api python -m valt.server.maintenance purge-deleted --dry-run
docker compose exec -T api python -m valt.server.maintenance purge-deleted
docker compose exec -T api python -m valt.server.maintenance prune-idempotency --dry-run
docker compose exec -T api python -m valt.server.maintenance prune-idempotency
```

Both commands default to `--older-than 30d`. Supply a positive whole number of
days with a `d` suffix, such as `--older-than 60d`. Dry runs report eligible
records without changing data. If you run Valt from source, use
`uv run --extra server python -m valt.server.maintenance` with the same
subcommands and options.

- **`purge-deleted`** permanently removes schemas and associated database rows
  for deactivated tenants whose requests are at least as old as the grace period.
  It removes the account after its last tenant is purged. Records inside the
  grace period are reported without failing the run. Active accounts or tenants,
  missing tenant rows, inconsistent ownership, and invalid tenant schema names
  are reported for operator review. This includes legacy requests for accounts
  that stayed active. A failed tenant purge rolls back and can be retried.
- **`prune-idempotency`** removes sync push replay records strictly older than the
  retention period. Once a record is pruned, reusing its key no longer replays
  the original response or conflicts with a different request body.

Both commands return `0` on success, including when there is nothing to do.
Exit `1` means a database error or a purge skipped for safety. Exit `2` means
the command arguments were invalid. Review the reported counts and skip reasons
when scheduling maintenance. For example, run the commands nightly from host
cron with paths adjusted for your checkout and Docker binary.

```cron
0 3 * * * cd /path/to/valt && /usr/bin/docker compose exec -T api python -m valt.server.maintenance purge-deleted
15 3 * * * cd /path/to/valt && /usr/bin/docker compose exec -T api python -m valt.server.maintenance prune-idempotency
```

Existing backups retain purged data until those backups expire under your
backup retention policy.

---

## Migrations

Migrations run automatically when the API container starts: its entrypoint
runs `alembic upgrade head` and then starts the server. Alembic applies all
pending migrations of one run in a single transaction, so a migration that
fails leaves the database at the revision it had before the run.

To run Alembic yourself, use a one-off container from the API image with the
entrypoint replaced. It starts neither the server nor an automatic upgrade, so
it works whether the API is running, stopped or failing at startup. The `db`
service must be running; `--no-deps` keeps Compose from recreating it.

```bash
docker compose run --rm --no-deps --entrypoint alembic api current   # revision of the database
docker compose run --rm --no-deps --entrypoint alembic api history   # revisions this image knows
docker compose run --rm --no-deps --entrypoint alembic api upgrade head
docker compose run --rm --no-deps --entrypoint alembic api check     # models and migrations agree
docker compose run --rm --no-deps --entrypoint sh api                # a shell in the image
```

### Downgrades and data

A downgrade restores a revision's schema, not always its data:

| Revision | Change | What downgrading past it restores |
|---|---|---|
| `004` | Removes billing, metering and device tracking | Tables and columns come back empty or with defaults. Plans, Stripe IDs, devices, usage and counters are lost. |
| `005` | Drops `deleted_tenants.purge_due_at` | The column, computed as the deletion request time plus 30 days. |
| `006` | Adds `users.token_version` | The previous schema: the column is dropped. |
| `007` | Lowercases account emails | Nothing: the original letter case is not kept. |

Migrations `004` and `007` are not reversible in data. Rolling back past either
of them means restoring a backup taken before the upgrade (see
[Restore](#restore)), not running a downgrade.

Downgrade with the image of the newer release, before you check out the older
one: an older image does not contain the newer migration scripts and cannot
downgrade from a revision it does not know. Stop the API first so the
entrypoint does not upgrade again:

```bash
docker compose stop api
docker compose run --rm --no-deps --entrypoint alembic api downgrade <older-head>   # e.g. 006
git checkout <older-release>
docker compose up -d --build --no-deps api
```

---

## Upgrading

Take a backup first (see [Backups](#backups)) and keep it until the new
release has run cleanly. Migrations `004` and `007` cannot be undone in data
(see [Downgrades and data](#downgrades-and-data)); rolling back past them means
restoring that backup, which also starts the release it was taken from. If the
API fails to start after the upgrade, see
[Recovery Procedures](#recovery-procedures).

```bash
git pull
docker compose up -d --build --no-deps api   # migrations run on startup
docker compose ps -q db                      # compare with the ID before the upgrade
docker compose logs api | grep -i migration
curl -fsS https://valt.example.com/api/v1/health
```

`--no-deps` rebuilds and recreates only the API container. Without it, Compose
may also recreate the database container if `docker-compose.yml` changed since
it started (for example a newer PostgreSQL image).

### Upgrading an install from before the 0.1.0 release

An install set up from an earlier checkout needs these steps once.

**1. Remove retired settings.** Delete these keys from `.env` and from any
`docker-compose.override.yml`:

| Setting | What happened |
|---|---|
| `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` | Removed with billing and plans. Nothing is metered. |
| `SELF_HOSTED` | Removed. Every install is self-hosted with no plan limits. |
| `LOG_FORMAT` | Removed. Logs are plain text. |
| `JWT_ALGORITHM` | Removed. Sessions are always signed with HS256. |
| `ENABLE_REGISTRATION` | Renamed to `REGISTRATION_ENABLED`, with a new meaning, below. |

Compose passes only the variables listed in `docker-compose.yml`, so a stale
key is ignored there. A server run from a source checkout refuses to start
while its `.env` contains a key it does not know.

**2. Decide on registration.** `REGISTRATION_ENABLED` defaults to `false`:
sign-up is open only until the first account exists. An install that already
has an account is closed to new sign-ups after the upgrade. Set
`REGISTRATION_ENABLED=true` only while you add accounts.

**3. Review the newer settings.** `TRUSTED_PROXY_IPS` (empty by default; set
it only after the [peer check](#4-proxy-trust-trusted_proxy_ips)) and the four
`SYNC_MAX_*` push limits in the
[environment reference](#environment-variables-reference). Keep `HOST_BIND`,
`SESSION_COOKIE_SECURE` and the `https://` entry in `ALLOWED_ORIGINS`.

**4. Resolve case-only duplicate emails if the migration stops.** Account
emails are now stored lowercased. The migration that lowercases existing
addresses first checks for accounts whose emails differ only by letter case.
If it finds any, it stops before changing anything and the API container
exits (Compose keeps restarting it until the duplicates are resolved). The log
gives the number of affected addresses, not the addresses. Find
them with:

```bash
docker compose exec db psql -U valt valt \
  -c "SELECT lower(email), count(*) FROM users GROUP BY 1 HAVING count(*) > 1;"
```

Rename or remove one account of each pair, then start the API again.

**5. Rebuild and verify.** Run the `--no-deps` commands above, then:

```bash
docker compose exec api id -u        # non-zero: the image runs as user valt
```

After the upgrade:

- **Everyone signs in again once.** Session tokens now carry a version claim,
  and tokens issued before the upgrade lack it, so existing dashboard sessions
  and saved session tokens are refused with `401`.
- **API keys keep working.** Clients configured with `valt init` and tools
  using the SDK need no change.

Check by logging in to the dashboard, creating and revoking an API key over
each URL you use (proxy and direct), and running `valt status` from a client.

---

## Monitoring

### Health endpoint

The health endpoint reports that the API process is up and its version. It does not check the database, so pair it with `docker compose ps` (the `db` service has its own healthcheck) or a monitor that exercises an authenticated call:

```bash
curl https://valt.example.com/api/v1/health
```

Use this in your uptime monitor.

### Sentry error tracking

Sentry is optional and `sentry-sdk` is not part of any install extra or the Docker image. Install it into the server environment (`uv pip install sentry-sdk`), then set in `.env`:

```bash
ERROR_MONITORING_ENABLED=true
SENTRY_DSN=https://key@sentry.io/project-id
```

Without `sentry-sdk` the server logs a warning and runs without error monitoring.

### Log monitoring

Logs are plain text on stdout. A JSON log format is not implemented. Ship them with your log collector:

```bash
docker compose logs -f api | your-log-shipper
```

Alerts to set up:
- Health check failing
- Disk usage above 80%
- High rate of 401/403 errors (potential brute force)

---

## Homeserver Setup (LAN HTTP + Tailscale HTTPS)

For a personal homeserver, the recommended shape is:

| Client | URL | Transport |
|---|---|---|
| Any client that can leave the LAN (laptops, phones) | `https://valt.tail1234.ts.net` | HTTPS, terminated by Tailscale Serve |
| A client that only ever runs on the home LAN | `http://valt.example.lan:8443` | Plain HTTP (see [LAN TLS decision](#lan-tls-decision)) |
| A client on the server itself | `http://127.0.0.1:8443` | Loopback |

Valt itself serves plain HTTP on `8443`. Tailscale Serve terminates HTTPS
for the MagicDNS hostname and proxies to `http://127.0.0.1:8443`. This avoids
certificate file management and renewal scripts while giving off-LAN clients a
normal HTTPS URL.

Both URLs reach the same server, database and API keys. Moving a client from
one URL to the other changes only its configured server URL; there is no
server-side migration, and client cursor state is not tied to the URL.

### Direct LAN exposure (plain HTTP)

The Docker Compose file reads these settings from `.env`:

| Setting | Default | When to override |
|---|---|---|
| `HOST_BIND` | `127.0.0.1` (loopback only) | Set to `0.0.0.0` so other machines on the LAN/Tailscale can reach the API. |
| `SESSION_COOKIE_SECURE` | `true` (HTTPS-only cookie) | Set to `false` if you're serving the dashboard over plain HTTP. Browsers DROP cookies marked `Secure` on HTTP, which makes dashboard logins silently fail to establish a session — login looks like it works (302), but `/cloud/settings` immediately bounces back to `/cloud/login`. |
| `ALLOWED_ORIGINS` | empty | List the HTTPS Tailscale origin (see below). |

Example `.env` for a homeserver that serves LAN HTTP and Tailscale HTTPS:

```bash
HOST_BIND=0.0.0.0
SESSION_COOKIE_SECURE=false
ALLOWED_ORIGINS=https://valt.tail1234.ts.net
TRUSTED_PROXY_IPS=
```

Leave `TRUSTED_PROXY_IPS` empty here. Tailscale Serve, LAN clients and local
clients usually reach the container through the same published port, and
therefore from the same peer address (see the
[peer check](#4-proxy-trust-trusted_proxy_ips)); trusting that address would let
any LAN device claim another client's address or an `https` scheme. With trust
empty, Valt sees Serve traffic as plain HTTP, so it sends no HSTS on the
Tailscale URL; Serve holds the TLS endpoint either way.

`ALLOWED_ORIGINS` is the list of browser origins Valt trusts, both for CORS and
for the same-origin (CSRF) check on cookie-authenticated changes such as
dashboard login and API-key creation. A request's own origin is always trusted,
which covers the LAN URL. Behind Tailscale Serve, Valt sees the proxied request
as plain `http://`, so the dashboard's `https://valt.tail1234.ts.net` origin
must be listed or dashboard login over the Tailscale URL fails with
`CSRF validation failed`. CLI and SDK clients send no `Origin` header and are
not affected.

List only origins that serve Valt itself. Other services on the same machine
often share its MagicDNS name on a different port (for example
`https://valt.tail1234.ts.net:8080`); listing one of those lets that service's
pages make credentialed requests to Valt. Remove stale entries when a port
moves.

If `SESSION_COOKIE_SECURE` stays `true` while `ALLOWED_ORIGINS` contains
HTTP origins, Valt logs a `WARNING` at startup describing the
mismatch — check `docker compose logs api` if dashboard logins behave
oddly.

`ALLOWED_ORIGINS` and the other `.env` settings are read when the container
is created. Apply a change with `docker compose up -d --no-deps api`: a plain
`restart` keeps the old environment, and without `--no-deps` Compose may also
recreate the database container if your checkout's `docker-compose.yml`
changed since it started (for example a newer PostgreSQL image). Confirm the
database container ID is unchanged afterwards.

### Enable Tailscale HTTPS

Prerequisites, set once by a tailnet admin in the Tailscale admin console:
MagicDNS enabled, and HTTPS Certificates enabled on the DNS page. Tailscale
issues certificates through Let's Encrypt, so the machine name and tailnet
name are published in public Certificate Transparency logs; do not use a
machine name that contains anything sensitive.

**Certificate path.** Tailscale Serve obtains the certificate for the node's
MagicDNS name (`valt.tail1234.ts.net`) and renews it automatically; the
Tailscale daemon holds it and terminates TLS. There are no certificate files to
install, rotate or reload. Do not export one with `tailscale cert` for this
setup: an exported file is yours to renew every 90 days and to reload into
whatever serves it.

Then run the helper on the homeserver:

```bash
./scripts/configure-tailscale-https.sh
```

The helper runs:

```bash
tailscale serve --yes --bg --https=443 http://127.0.0.1:8443
```

It changes nothing when the node's HTTPS port already serves something else:
it prints the existing handler and exits with code `73`. The check and the
write are separate `tailscale` calls, so do not change the node's Serve
configuration from anywhere else while the helper runs. Pick another port with
`TAILSCALE_HTTPS_PORT`, or remove the existing handler first. When the port
already proxies to Valt, the helper leaves it unchanged and only validates.
If you remapped Valt's host port (for example in a
`docker-compose.override.yml`), point the helper at it:

```bash
VALT_LOCAL_URL=http://127.0.0.1:9443 ./scripts/configure-tailscale-https.sh
```

If Serve is disabled for the tailnet, the helper prints Tailscale's enablement
URL and exits with code `78`. Open that URL as a tailnet admin, enable Serve,
then rerun the helper. Tailscale documents the command shape in its
[`tailscale serve` reference](https://tailscale.com/docs/reference/tailscale-cli/serve).

The Serve configuration persists across reboots. To remove it:

```bash
tailscale serve --https=443 off
```

Validate both access paths:

```bash
curl -fsS http://valt.example.lan:8443/api/v1/health
curl -fsS https://valt.tail1234.ts.net/api/v1/health
```

Configure clients with the HTTPS Tailscale URL when they may run away from the
LAN:

```bash
valt init --server https://valt.tail1234.ts.net
```

Use the LAN URL only for local-only clients or explicit home/away dual-URL
configuration:

```bash
valt init --server http://valt.example.lan:8443
```

For HTTP URLs with a non-loopback host, `valt init` warns before sending the API key.

### LAN TLS decision

`valt.example.lan` stays HTTP-only.

**Trust assumption.** Every machine on the LAN segment is trusted. Over plain
HTTP, any machine that can observe or alter LAN traffic can read API keys
(sent as bearer tokens on every request), dashboard session cookies and synced
content, and can modify responses. Tailscale traffic is encrypted end to end
and does not depend on this assumption.

**Why not LAN TLS.** `.lan` names are not public, so no public CA issues
certificates for them. Validated LAN TLS means distributing a private CA root
(mkcert, smallstep) or a self-signed certificate to every client, or running
a reverse proxy (for example Caddy) with an internal CA, or using a real domain
name with DNS-01 validation and LAN-only DNS records. Each adds a certificate
lifecycle to own.

**Revisit trigger.** Revisit as soon as the LAN carries machines you would not
hand an API key to: IoT gadgets, guest laptops, other people's computers, or a
second network the server is attached to. Until then, prefer the HTTPS
Tailscale URL for any client that can use it.

### Auto-start Docker on boot (macOS homeserver)

Valt's containers carry `restart: unless-stopped`, so Docker brings them back as
soon as the daemon is running. On a macOS homeserver running Colima, Colima
itself does NOT auto-start — after a reboot or VM crash, nothing wakes it back
up, and clients see the API unreachable until someone runs `colima start`
manually. `colima status` then reports that colima is not running.

Install a LaunchAgent that runs `colima start` at user login. Enable macOS
automatic login (System Settings > Users & Groups) so the agent fires after an
unattended reboot. Replace `USERNAME` below with your macOS user name.

`~/Library/LaunchAgents/com.example.colima.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.colima</string>
  <key>ProgramArguments</key>
  <array>
    <string>/opt/homebrew/bin/colima</string>
    <string>start</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>HOME</key>
    <string>/Users/USERNAME</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <false/>
  <key>StandardOutPath</key>
  <string>/Users/USERNAME/Library/Logs/colima.launchd.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/USERNAME/Library/Logs/colima.launchd.log</string>
</dict>
</plist>
```

The explicit `PATH` is required. launchd jobs inherit only
`/usr/bin:/bin:/usr/sbin:/sbin`, which excludes Homebrew. Colima checks for
`limactl` on `PATH` before it does anything else, so without `/opt/homebrew/bin`
in the agent's environment it fails with
`dependency check failed for VM: lima not found` even though Lima is installed.
That error always means Colima could not find `limactl` in its own
environment, never that the VM is stopped: fix the `PATH` the command runs
with (`launchctl print gui/$(id -u)/com.example.colima` shows the agent's
environment and last exit status).

Load the agent:

```bash
plutil -lint ~/Library/LaunchAgents/com.example.colima.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.colima.plist
launchctl list | grep com.example.colima
```

Validate end to end by rebooting and confirming `curl http://valt.example.lan:8443/api/v1/health`
returns `{"status":"ok",...}` without manual intervention.

---

## Recovery Procedures

**API container fails at startup**

The entrypoint runs `alembic upgrade head` before the server starts, so a
failing migration (or a server that fails at startup) makes the container exit, and Compose restarts it and
retries the migration in a loop. `docker compose exec` cannot reach a
container that keeps exiting; use one-off containers instead.

```bash
docker compose stop api                                              # end the restart loop
docker compose logs --tail 100 api                                   # read the error
docker compose run --rm --no-deps --entrypoint alembic api current   # where the database is
```

A failed migration run leaves the database at the revision it had before the
run, so nothing is half-applied. Then either:

- **Fix the cause and start again**, when the log names something you can
  correct, such as the case-only duplicate emails in
  [step 4 of the 0.1.0 upgrade](#upgrading-an-install-from-before-the-010-release).
  Use `docker compose exec db psql -X -U valt valt` or a shell in the image
  (`docker compose run --rm --no-deps --entrypoint sh api`), then
  `docker compose up -d --no-deps api`.
- **Return to the previous release.** If `alembic current` shows that
  release's revision, check it out and start it:
  `git checkout <previous release>` and
  `docker compose up -d --build --no-deps api`. If the migrations completed and
  the server itself fails, downgrade first as in
  [Downgrades and data](#downgrades-and-data), or restore the backup taken
  before the upgrade when the rollback crosses `004` or `007`.

**Bad migration shipped**

If a migration completed but left data wrong, stop the API
(`docker compose stop api`) and restore the backup taken before the upgrade
(see [Restore](#restore)). Start the release the backup came from and resync
every client before normal sync resumes. Downgrading helps only when every
revision you roll back is reversible in data (see [Downgrades and
data](#downgrades-and-data)).

**Database volume lost**

Start the database alone, which creates a fresh, empty `valt` database, then
follow [Restore](#restore) from step 1 with the latest backup:

```bash
docker compose up -d db
```

**Compromised API key**

Revoke in the dashboard at `/cloud/settings`, or directly in the database:

```bash
docker compose exec db psql -U valt valt \
  -c "UPDATE api_keys SET is_active = false WHERE key_id = '<key_id>';"
```

**Client needs full resync**

On the client, pull every page from cursor zero:

```bash
valt pull --all --cursor 0 --out entries.json
```

`--all` follows `has_more` until the server has returned everything and writes
one JSON array in pull order (tombstones included, with `is_deleted: true`).
Apply the entries in that order: a later entry for the same
`(producer, source_id)` supersedes an earlier one. If any page fails, the
command exits `1` and writes nothing. SDK clients use `client.sync.iter_pull()`
and persist each page's `next_cursor` only after applying that page.
