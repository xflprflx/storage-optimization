#!/bin/sh
# Backup diário do PostgreSQL do Slotta (formato custom, comprimido), guardando 14 dias.
# cron:  0 3 * * * ~/slotta/deploy/backup.sh >> ~/backups/slotta.log 2>&1
# Restaurar:  docker compose exec -T db pg_restore -U slotta -d slotta --clean < arquivo.dump
# Mande cópias para fora da VPS (rclone, scp): os dumps ficam no mesmo disco do banco.
set -e
D="$HOME/backups/slotta"
mkdir -p "$D"
cd "$HOME/slotta"
docker compose exec -T db pg_dump -U slotta -Fc slotta > "$D/slotta_$(date +%F_%H%M).dump"
find "$D" -name '*.dump' -mtime +14 -delete
echo "$(date '+%F %T') backup ok"
