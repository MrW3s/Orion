#!/usr/bin/env bash
# Nightly Orion backup: a consistent copy of the SQLite database plus the secret key
# (without the key, users' saved AI keys can't be decrypted). Keeps the last 14.
#
#   Docker:   ./backup.sh docker        (copies out of the "orion" container)
#   systemd:  ./backup.sh /var/lib/orion
#
# Cron, 3:15 every night:   15 3 * * * /opt/orion/deploy/homelab/backup.sh docker
set -euo pipefail
SRC="${1:-docker}"
DEST="${ORION_BACKUP_DIR:-$HOME/orion-backups}"
STAMP="$(date +%Y%m%d-%H%M%S)"
mkdir -p "$DEST"

SNAPSHOT='import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close()'
if [ "$SRC" = "docker" ]; then
  docker exec orion python -c "$SNAPSHOT" /data/db.sqlite3 /tmp/orion-backup.sqlite3
  docker cp orion:/tmp/orion-backup.sqlite3 "$DEST/orion-$STAMP.sqlite3"
  docker exec orion rm -f /tmp/orion-backup.sqlite3
  docker cp orion:/data/secret.key "$DEST/secret-$STAMP.key" 2>/dev/null || true
else
  python3 -c "$SNAPSHOT" "$SRC/db.sqlite3" "$DEST/orion-$STAMP.sqlite3"
  cp "$SRC/secret.key" "$DEST/secret-$STAMP.key" 2>/dev/null || true
fi
chmod 600 "$DEST"/*-"$STAMP".* 2>/dev/null || true
ls -1t "$DEST"/orion-*.sqlite3 | tail -n +15 | xargs -r rm -f
ls -1t "$DEST"/secret-*.key 2>/dev/null | tail -n +15 | xargs -r rm -f
echo "Backed up to $DEST/orion-$STAMP.sqlite3"
