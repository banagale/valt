# Valt Deployment Guide

This guide covers deploying Valt in production. Valt runs as two Docker containers: the API server and PostgreSQL.

---

## Prerequisites

- Docker and Docker Compose v2
- A domain name with DNS pointed at your server (for SSL)
- A reverse proxy (Caddy recommended, nginx as alternative)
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

The server starts at `http://localhost:8443`. Migrations run automatically on startup.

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

# Stronger database password
DB_PASSWORD=<strong-random-password>

# Disable new registrations after you have your account
ENABLE_REGISTRATION=false

# Set to json for structured logs (easier to parse with log aggregators)
LOG_FORMAT=json

# Your domain for CORS (comma-separated if multiple)
ALLOWED_ORIGINS=https://valt.yourdomain.com

# Disable API docs in production
ENABLE_DOCS=false
```

### 2. Docker Compose for production

`docker-compose.prod.yml` is an override layered on `docker-compose.yml`: it switches logs to JSON and stops publishing the database port. Pass both files:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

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
| `DB_PASSWORD` | Yes | `valt` | PostgreSQL password |
| `API_SECRET_KEY` | Yes | | JWT signing secret |
| `ENABLE_REGISTRATION` | No | `true` | Allow new sign-ups |
| `ENABLE_DOCS` | No | `false` | Expose `/docs` endpoint |
| `ALLOWED_ORIGINS` | No | | CORS allowed origins (comma-separated) |
| `LOG_LEVEL` | No | `info` | Log level |
| `LOG_FORMAT` | No | `text` | `text` or `json` |
| `JWT_TOKEN_EXPIRE_HOURS` | No | `24` | Session duration |
| `STRIPE_SECRET_KEY` | No | | Stripe secret key |
| `STRIPE_WEBHOOK_SECRET` | No | | Stripe webhook signing secret |
| `SELF_HOSTED` | No | `true` | Disables billing features |
| `ERROR_MONITORING_ENABLED` | No | `false` | Enable Sentry |
| `SENTRY_DSN` | No | | Sentry DSN |
| `BACKUP_PASSPHRASE_FILE` | No | `/opt/valt/.backup-passphrase` | GPG passphrase file path |

---

## Backups

Backups are critical. Never skip this step before accepting real user data.

### Automated backup script

The `scripts/backup.sh` script dumps PostgreSQL, encrypts it with GPG, and uploads to off-site storage.

Set up the passphrase file:

```bash
# Create passphrase file (not on the same volume as the DB)
echo "your-strong-passphrase" > /opt/valt/.backup-passphrase
chmod 600 /opt/valt/.backup-passphrase
```

Update `BACKUP_PASSPHRASE_FILE` in `.env` to point to this file.

Run a backup manually:

```bash
./scripts/backup.sh
```

Schedule daily backups via cron:

```bash
# Edit crontab
crontab -e

# Add: run backup at 2am daily
0 2 * * * /path/to/valt/scripts/backup.sh >> /var/log/valt-backup.log 2>&1
```

### Restore

To restore from a backup:

```bash
./scripts/restore.sh <backup-file>
```

The restore script downloads, decrypts, and restores the database, then verifies the restore succeeded.

**Backup retention target:**
- 30 days of daily snapshots
- 12 months of monthly snapshots

Store backups off-site (S3, Backblaze, etc.). Do not store backups on the same server or volume as the database.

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

The deploy script handles pulling the latest code, rebuilding, running migrations, verifying health, and rolling back on failure:

```bash
./scripts/deploy.sh user@your-server
```

For manual deploys:

```bash
git pull
docker compose build api
docker compose up -d api
# Verify
curl https://valt.yourdomain.com/api/v1/health
```

---

## Monitoring

### Health endpoint

The health endpoint checks database connectivity:

```bash
curl https://valt.yourdomain.com/api/v1/health
```

Use this in your uptime monitor (UptimeRobot, Healthchecks.io, etc.).

### Sentry error tracking

Set in `.env`:

```bash
ERROR_MONITORING_ENABLED=true
SENTRY_DSN=https://key@sentry.io/project-id
```

### Log monitoring

In production, use `LOG_FORMAT=json` and pipe logs to your log aggregator (Datadog, Loki, CloudWatch, etc.):

```bash
docker compose logs -f api | your-log-shipper
```

Alerts to set up:
- Health check failing
- Disk usage above 80%
- High rate of 401/403 errors (potential brute force)
- Payment failures (from Stripe dashboard or logs)

---

## Homeserver Setup (Tailscale)

To run Valt on a home server accessible only over Tailscale:

1. Install Tailscale on your server: `curl -fsSL https://tailscale.com/install.sh | sh`
2. Authenticate: `sudo tailscale up`
3. Note your Tailscale IP (a `100.x.y.z` address)
4. Configure your reverse proxy to listen on the Tailscale interface only
5. Set `ALLOWED_ORIGINS` to your Tailscale hostname

With MagicDNS enabled in Tailscale, your server is reachable at `https://hostname.tail1234.ts.net`. Tailscale provides TLS certificates for MagicDNS hostnames automatically.

Configure `valt init` with your Tailscale hostname:

```bash
valt init --server https://hostname.tail1234.ts.net
```

### Direct LAN exposure (no reverse proxy)

If you want Valt reachable directly on your LAN (typical for home / lab
deployments where TLS is not yet set up), there are two settings the
`docker-compose.yml` reads from `.env`:

| Setting | Default | When to override |
|---|---|---|
| `HOST_BIND` | `127.0.0.1` (loopback only) | Set to `0.0.0.0` so other devices on the LAN/Tailscale can reach the API. |
| `SESSION_COOKIE_SECURE` | `true` (HTTPS-only cookie) | Set to `false` if you're serving the dashboard over plain HTTP. Browsers DROP cookies marked `Secure` on HTTP, which makes dashboard logins silently fail to establish a session — login looks like it works (302), but `/cloud/settings` immediately bounces back to `/cloud/login`. |

Example `.env` for a Tailscale-only homeserver running plain HTTP on
the LAN, fronted by Tailscale's TLS at the edge:

```bash
HOST_BIND=0.0.0.0
SESSION_COOKIE_SECURE=false
ALLOWED_ORIGINS=http://valt.example.lan:8443,https://valt.tail1234.ts.net:8443
```

If `SESSION_COOKIE_SECURE` stays `true` while `ALLOWED_ORIGINS` contains
HTTP origins, Valt logs a `WARNING` at startup describing the
mismatch — check `docker compose logs api` if dashboard logins behave
oddly.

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
# If data-destructive, restore from backup:
./scripts/restore.sh <last-good-backup>
```

**Database volume lost**

```bash
./scripts/restore.sh <latest-backup>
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
