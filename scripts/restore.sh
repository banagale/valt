#!/bin/bash
set -euo pipefail

# Usage: ./scripts/restore.sh <backup_file>
BACKUP_FILE="${1:?Usage: restore.sh <backup_file>}"

echo "WARNING: This will overwrite the current database!"
read -p "Type 'yes' to continue: " CONFIRM
if [ "$CONFIRM" != "yes" ]; then
    echo "Aborted."
    exit 1
fi

echo "Restoring from: $BACKUP_FILE"
gpg --decrypt --batch --passphrase-file /opt/valt/.backup-passphrase "$BACKUP_FILE" | gunzip | docker compose exec -T db psql -U valt valt

echo "Restore complete. Verify data integrity."
