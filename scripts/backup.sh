#!/bin/bash
set -euo pipefail

# Usage: ./scripts/backup.sh [backup_dir]
BACKUP_DIR="${1:-/var/backups/valt}"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_FILE="$BACKUP_DIR/valt_${TIMESTAMP}.sql.gz.gpg"

mkdir -p "$BACKUP_DIR"

echo "Backing up Valt database..."
docker compose exec -T db pg_dump -U valt valt | gzip | gpg --symmetric --batch --passphrase-file /opt/valt/.backup-passphrase -o "$BACKUP_FILE"

echo "Backup saved to: $BACKUP_FILE"
echo "Size: $(du -h "$BACKUP_FILE" | cut -f1)"

# Retain 30 daily + 12 monthly
find "$BACKUP_DIR" -name "valt_*.sql.gz.gpg" -mtime +30 -not -name "valt_*01_*.sql.gz.gpg" -delete
echo "Cleanup complete."
