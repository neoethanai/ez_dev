#!/usr/bin/env bash
# Compressed daily pg_dump with 14-day retention.
# Example cron (host): 0 2 * * * cd /srv/ezzibook && ./scripts/backup_db.sh >> backups/backup.log 2>&1
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-./backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
POSTGRES_HOST="${POSTGRES_HOST:-localhost}"
POSTGRES_PORT="${POSTGRES_PORT:-5432}"
POSTGRES_DB="${POSTGRES_DB:-ezzibook}"
POSTGRES_USER="${POSTGRES_USER:-ezzibook}"

mkdir -p "$BACKUP_DIR"
stamp="$(date +%Y%m%d-%H%M%S)"
backup_file="$BACKUP_DIR/${POSTGRES_DB}-${stamp}.sql.gz"

PGPASSWORD="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is required}" \
  pg_dump -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  | gzip > "$backup_file"

find "$BACKUP_DIR" -type f -name "${POSTGRES_DB}-*.sql.gz" -mtime "+${RETENTION_DAYS}" -delete
echo "Backup written to $backup_file"
