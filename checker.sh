#!/usr/bin/env bash
# Браузерный проверяльщик отзывов на этом сервере.
#   bash checker.sh test "ССЫЛКА"  — проверить одну ссылку (скрин: /opt/taskbot/checker-data/test_shot.jpg)
#   bash checker.sh on             — включить постоянную проверку (каждые 10 минут)
#   bash checker.sh off            — выключить
#   bash checker.sh log            — журнал проверяльщика
set -e
cd "$(dirname "$0")"
mkdir -p checker-data
envset() { if grep -q "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else echo "$1=$2" >> .env; fi; }
profiles() { grep "^COMPOSE_PROFILES=" .env 2>/dev/null | cut -d= -f2; }
case "$1" in
  test)
    [ -n "$2" ] || { echo "Нужна ссылка: bash checker.sh test \"https://…\""; exit 1; }
    echo "Собираю браузер (первый раз 3–5 минут)…"
    docker compose --profile checker build -q checker
    docker compose --profile checker run --rm --no-deps checker python /agent/review_agent.py test "$2"
    echo "Память сейчас:"; free -m | head -2
    ;;
  on)
    TOKEN=$(docker compose exec -T bot python -m bot.reviewcheck token | tail -1)
    [ -n "$TOKEN" ] || { echo "Не получил токен — бот запущен?"; exit 1; }
    envset AGENT_TOKEN "$TOKEN"
    P=$(profiles); case ",$P," in *",checker,"*) ;; *) envset COMPOSE_PROFILES "$(echo "${P:+$P,}checker")" ;; esac
    docker compose up -d --build checker
    echo "Включено. В админке бота: Проверка → «На месте?» → 🤖 → «Кто проверяет: агент»."
    ;;
  off)
    P=$(profiles | tr ',' '\n' | grep -v '^checker$' | paste -sd, -)
    envset COMPOSE_PROFILES "$P"
    docker compose --profile checker stop checker >/dev/null 2>&1 || true
    docker compose --profile checker rm -f checker >/dev/null 2>&1 || true
    echo "Выключено."
    ;;
  log)
    tail -n 40 checker-data/agent.log 2>/dev/null || docker compose --profile checker logs --tail 40 checker
    ;;
  *)
    sed -n '2,6p' "$0"
    ;;
esac
