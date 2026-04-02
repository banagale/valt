#!/bin/bash
set -euo pipefail

# Usage: ./scripts/deploy.sh [user@host]
HOST="${1:?Usage: deploy.sh user@host}"

echo "Deploying Valt to $HOST..."

# Pull latest
ssh "$HOST" "cd /opt/valt && git pull origin main"

# Rebuild
ssh "$HOST" "cd /opt/valt && docker compose -f docker-compose.yml -f docker-compose.prod.yml build"

# Restart with zero-downtime
ssh "$HOST" "cd /opt/valt && docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d"

# Wait for health check
echo "Waiting for health check..."
for i in $(seq 1 30); do
    if ssh "$HOST" "curl -sf http://localhost:8443/api/v1/health > /dev/null 2>&1"; then
        echo "Health check passed."
        exit 0
    fi
    sleep 2
done

echo "ERROR: Health check failed after 60 seconds. Rolling back..."
ssh "$HOST" "cd /opt/valt && docker compose -f docker-compose.yml -f docker-compose.prod.yml down && git checkout HEAD~1 && docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d"
exit 1
