#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p backups
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
name="watchbridge-${stamp}.tar.gz"

docker compose exec -T watchbridge python -m watchbridge.cli backup --output "/data/backups/${name}"
docker compose cp "watchbridge:/data/backups/${name}" "backups/${name}"

echo "Backup copied to backups/${name}"
