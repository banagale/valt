#!/bin/sh
set -e
echo "Running database migrations..."
/app/.venv/bin/alembic upgrade head
echo "Starting Valt server..."
exec /app/.venv/bin/uvicorn valt.server.main:app --host 0.0.0.0 --port 8443 --no-proxy-headers
