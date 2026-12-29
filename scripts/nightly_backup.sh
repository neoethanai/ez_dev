#!/usr/bin/env bash
set -euo pipefail
cd /opt/ezzibook

# Dump PostgreSQL database (compressed) & keep last 7 daily dumps
STAMP=$(TZ='Asia/Kolkata' date +%Y-%m-%d)
sudo -u postgres pg_dump ezzibook | gzip > "/opt/ezzibook/backups/ezzibook_${STAMP}.sql.gz"
ls -1t /opt/ezzibook/backups/ezzibook_*.sql.gz | tail -n +8 | xargs -r rm -f

# Commit & push latest code + DB dump to private GitHub backup repo
git add -A
if ! git diff --cached --quiet; then
    git commit -m "backup(nightly): DB & code snapshot ${STAMP} IST"
    git push origin main
fi
