#!/bin/sh
# Ежедневная копия базы в /opt/taskbot/backups (на сервере), хранится KEEP последних.
# Делается ночью: 01:30 UTC = 04:30 по Москве. Сжатая копия небольшой базы занимает единицы мегабайт,
# pg_dump идёт с самым низким приоритетом (nice 19) и на работу бота не влияет.
# Восстановить: gunzip -c backups/taskbot-ДАТА.sql.gz | docker compose exec -T db psql -U taskbot taskbot
set -u
KEEP="${KEEP:-7}"

dump() {
  f="/backups/taskbot-$(date -u +%Y-%m-%d).sql.gz"
  if nice -n 19 pg_dump --no-owner --no-privileges | gzip -6 > "$f.tmp"; then
    mv "$f.tmp" "$f"
    echo "backup ok: $f $(du -h "$f" | cut -f1)"
  else
    rm -f "$f.tmp"
    echo "backup FAILED"
  fi
  ls -1t /backups/taskbot-*.sql.gz 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f
}

sleep 60
# первая копия сразу после запуска, если за сегодня её ещё нет
[ -f "/backups/taskbot-$(date -u +%Y-%m-%d).sql.gz" ] || dump
while true; do
  if [ "$(date -u +%H%M)" = "0130" ]; then
    dump
    sleep 70
  fi
  sleep 30
done
