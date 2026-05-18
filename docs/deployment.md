# Valt Deployment Guide

This guide covers deploying Valt in production. Valt runs as two Docker containers: the API server and PostgreSQL.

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

# Disable new registrations after you have your account
ENABLE_REGISTRATION=false

# Your domain for CORS (comma-separated if multiple)
ALLOWED_ORIGINS=https://valt.yourdomain.com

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
valt.yourdomain.com {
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
    server_name valt.yourdomain.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    server_name valt.yourdomain.com;

    ssl_certificate /etc/letsencrypt/live/valt.yourdomain.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/valt.yourdomain.com/privkey.pem;

    location / {
        proxy_pass http://localhost:8443;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Use Certbot to obtain certificates: `certbot --nginx -d valt.yourdomain.com`

---

## Environment Variables Reference

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DB_PASSWORD` | Yes | | PostgreSQL password; compose refuses to start without it |
| `API_SECRET_KEY` | Yes | | JWT signing secret, 32+ characters; the server refuses to start when it is empty, short, or a known placeholder |
| `ENABLE_REGISTRATION` | No | `true` | Allow new sign-ups |
| `ENABLE_DOCS` | No | `false` | Expose `/docs` endpoint |
| `ALLOWED_ORIGINS` | No | | CORS allowed origins (comma-separated) |
| `LOG_LEVEL` | No | `info` | Log level |
| `HOST_BIND` | No | `127.0.0.1` | Host interface for the 8443 port mapping (`0.0.0.0` to reach it from other machines) |
| `SESSION_COOKIE_SECURE` | No | `true` | Set `false` when the dashboard is served over plain HTTP |
| `DATABASE_URL` | No | built from `DB_PASSWORD` by compose | Set it yourself only when running outside Docker Compose |
| `JWT_TOKEN_EXPIRE_HOURS` | No | `24` | Session duration |
| `STRIPE_SECRET_KEY` | No | | Stripe secret key |
| `STRIPE_WEBHOOK_SECRET` | No | | Stripe webhook signing secret |
| `STRIPE_PRO_PRICE_ID` | No | | Stripe price for the Pro plan (from `scripts/stripe_setup.py`) |
| `SELF_HOSTED` | No | `true` | Bypasses plan limits |
| `ERROR_MONITORING_ENABLED` | No | `false` | Enable Sentry (needs `sentry-sdk` installed; see Monitoring) |
| `SENTRY_DSN` | No | | Sentry DSN |

---

## Backups

Back up before accepting real data. All state lives in the `db` service, so a logical dump is enough:

```bash
# Dump, compress and encrypt (keep the passphrase file off the database volume)
docker compose exec -T db pg_dump -U valt valt | gzip \
  | gpg --symmetric --batch --passphrase-file /path/to/backup-passphrase \
  -o "valt_$(date +%Y%m%d_%H%M%S).sql.gz.gpg"
```

Schedule it with cron or a systemd timer, keep copies off the server, and test a restore regularly.

### Restore

```bash
gpg --decrypt --batch --passphrase-file /path/to/backup-passphrase BACKUP.sql.gz.gpg \
  | gunzip | docker compose exec -T db psql -U valt valt
```

---

## Migrations

Migrations run automatically when the container starts. To run them manually:

```bash
docker compose exec api alembic upgrade head
```

To roll back one migration:

```bash
docker compose exec api alembic downgrade -1
```

Check that models and migrations are in sync:

```bash
docker compose exec api alembic check
```

---

## Deploying updates

```bash
git pull
docker compose build api
docker compose up -d api      # migrations run on startup
curl https://valt.yourdomain.com/api/v1/health
```

Take a backup first; to roll back, check out the previous release and repeat.

---

## Monitoring

### Health endpoint

The health endpoint reports that the API process is up and its version. It does not check the database, so pair it with `docker compose ps` (the `db` service has its own healthcheck) or a monitor that exercises an authenticated call:

```bash
curl https://valt.yourdomain.com/api/v1/health
```

Use this in your uptime monitor (UptimeRobot, Healthchecks.io, etc.).

### Sentry error tracking

Sentry is optional and `sentry-sdk` is not part of any install extra or the Docker image. Install it into the server environment (`uv pip install sentry-sdk`), then set in `.env`:

```bash
ERROR_MONITORING_ENABLED=true
SENTRY_DSN=https://key@sentry.io/project-id
```

Without `sentry-sdk` the server logs a warning and runs without error monitoring.

### Log monitoring

Logs are plain text on stdout (there is no JSON log format yet). Ship them with your log collector:

```bash
docker compose logs -f api | your-log-shipper
```

Alerts to set up:
- Health check failing
- Disk usage above 80%
- High rate of 401/403 errors (potential brute force)
- Payment failures (from Stripe dashboard or logs)

---

## Homeserver Setup (LAN HTTP + Tailscale HTTPS)

For a personal homeserver, the recommended v1 shape is:

- LAN URL: `http://valt.example.lan:8443`
- Tailscale URL: `https://valt.tail1234.ts.net`

Valt itself still serves plain HTTP on `8443`. Tailscale Serve terminates HTTPS
for the MagicDNS hostname and proxies to `http://127.0.0.1:8443`. This avoids
certificate file management and renewal scripts while giving off-LAN clients a
normal HTTPS URL.

### Configure Valt For LAN Access

The Docker Compose file reads these settings from `.env`:

| Setting | Default | When to override |
|---|---|---|
| `HOST_BIND` | `127.0.0.1` (loopback only) | Set to `0.0.0.0` so other devices on the LAN/Tailscale can reach the API. |
| `SESSION_COOKIE_SECURE` | `true` (HTTPS-only cookie) | Set to `false` if you're serving the dashboard over plain HTTP. Browsers DROP cookies marked `Secure` on HTTP, which makes dashboard logins silently fail to establish a session — login looks like it works (302), but `/cloud/settings` immediately bounces back to `/cloud/login`. |

Example `.env` for a homeserver that serves LAN HTTP and Tailscale HTTPS:

```bash
HOST_BIND=0.0.0.0
SESSION_COOKIE_SECURE=false
ALLOWED_ORIGINS=http://valt.example.lan:8443,https://valt.tail1234.ts.net
```

If `SESSION_COOKIE_SECURE` stays `true` while `ALLOWED_ORIGINS` contains
HTTP origins, Valt logs a `WARNING` at startup describing the
mismatch — check `docker compose logs api` if dashboard logins behave
oddly.

### Enable Tailscale HTTPS

Tailscale Serve must be enabled for the tailnet before the server can advertise
an HTTPS endpoint. Tailscale documents the current command shape in its
[`tailscale serve` reference](https://tailscale.com/docs/reference/tailscale-cli/serve).
Then run the helper on the homeserver:

```bash
./scripts/configure-tailscale-https.sh
```

The helper runs:

```bash
tailscale serve --yes --bg --https=443 http://127.0.0.1:8443
```

If Serve is disabled for the tailnet, the helper prints Tailscale's enablement
URL and exits with code `78`. Open that URL as a tailnet admin, enable Serve,
then rerun the helper.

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

### LAN TLS Decision

`valt.example.lan` remains HTTP-only for v1. The LAN is treated as trusted for this
personal deployment, and adding TLS for `.lan` would require distributing a
private CA root or self-signed certificate to every client. Revisit this if the
LAN becomes less trusted, such as shared guest devices, IoT devices, or broader
household access.

### Auto-start Docker on boot (macOS homeserver)

Valt's containers carry `restart: unless-stopped`, so Docker brings them back as
soon as the daemon is running. On a macOS homeserver running Colima, Colima
itself does NOT auto-start — after a reboot or VM crash, nothing wakes it back
up, and clients see the API unreachable until someone runs `colima start`
manually. The symptom in `colima status` is a confusing
`dependency check failed for VM: lima not found`, even when `lima` is installed
and on `PATH`. The real cause is that the colima VM is not running; the error
text references lima only because the dependency probe is the first thing that
fires.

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

The explicit `PATH` is required. Non-interactive shells inherit only
`/usr/bin:/bin:/usr/sbin:/sbin`, which excludes Homebrew. Colima invokes
`limactl` by name, so without `/opt/homebrew/bin` in the agent's environment
it emits the same misleading "lima not found" error described above.

Load the agent:

```bash
plutil -lint ~/Library/LaunchAgents/com.example.colima.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.colima.plist
launchctl list | grep com.example.colima
```

Validate end to end by rebooting and confirming `curl http://valt.example.lan:8443/api/v1/health`
returns `{"status":"ok"}` without manual intervention.

---

## Stripe Billing Setup (Hosted Only)

If you want to enable billing on your hosted instance:

1. Create a Stripe account at stripe.com
2. Run the setup script to create products and prices:

```bash
uv run python scripts/stripe_setup.py
```

3. Add the Stripe keys to `.env`:

```bash
STRIPE_SECRET_KEY=sk_live_...
STRIPE_WEBHOOK_SECRET=whsec_...
SELF_HOSTED=false
```

4. Configure the webhook endpoint in the Stripe dashboard:
   - URL: `https://yourdomain.com/api/v1/billing/webhook`
   - Events: `checkout.session.completed`, `customer.subscription.updated`, `customer.subscription.deleted`, `invoice.payment_failed`

---

## Recovery Procedures

**Bad migration shipped**

```bash
docker compose exec api alembic downgrade -1
# If data-destructive, restore the last good backup (see Backups > Restore)
```

**Database volume lost**

```bash
docker compose up -d db
# restore the latest backup (see Backups > Restore), then
docker compose up -d
curl https://yourdomain.com/api/v1/health
```

**Compromised API key**

Revoke in the dashboard at `/cloud/settings`, or directly in the database:

```bash
docker compose exec db psql -U valt valt \
  -c "UPDATE api_keys SET is_active = false WHERE key_id = '<key_id>';"
```

**Client needs full resync**

On the client, reset the cursor to zero:

```bash
valt pull --cursor 0 --out entries.json
```
