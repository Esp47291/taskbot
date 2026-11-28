#!/usr/bin/env bash
# Установка и обновление бота на сервере (Ubuntu/Debian):
#   curl -fsSL https://raw.githubusercontent.com/Esp47291/taskbot/main/deploy.sh -o /tmp/deploy.sh && sudo bash /tmp/deploy.sh
# Повторный запуск = обновление кода и перезапуск. Файл .env при этом не трогается.
set -euo pipefail

REPO="https://github.com/Esp47291/taskbot.git"
DIR="/opt/taskbot"

if [ "$(id -u)" -ne 0 ]; then
  echo "Запустите через sudo: sudo bash $0"
  exit 1
fi

pkg_install() {
  if command -v apt-get >/dev/null; then
    DEBIAN_FRONTEND=noninteractive apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@"
  elif command -v dnf >/dev/null; then
    dnf install -y -q "$@"
  else
    yum install -y -q "$@"
  fi
}

echo "==> 1/4 Проверяю git и Docker"
command -v git >/dev/null || pkg_install git
command -v curl >/dev/null || pkg_install curl
if ! command -v docker >/dev/null; then
  echo "    Docker не найден, ставлю с get.docker.com (1-3 минуты)..."
  if ! curl -fsSL https://get.docker.com | sh; then
    echo "    Официальный установщик не подошёл для этой версии ОС, ставлю Docker из репозитория дистрибутива"
    pkg_install docker.io
  fi
fi
systemctl enable --now docker >/dev/null 2>&1 || true
if ! docker compose version >/dev/null 2>&1; then
  pkg_install docker-compose-plugin 2>/dev/null || pkg_install docker-compose-v2
fi
docker compose version

echo "==> 2/4 Код бота"
if [ -d "$DIR/.git" ]; then
  git -C "$DIR" pull --ff-only
else
  git clone "$REPO" "$DIR"
fi
cd "$DIR"

if [ ! -f .env ]; then
  echo "==> 3/4 Настройка (.env)"
  while true; do
    read -rsp "    Токен бота от @BotFather (при вводе не отображается): " BOT_TOKEN </dev/tty; echo
    [[ "$BOT_TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]{30,}$ ]] && break
    echo "    Не похоже на токен (формат 123456789:AA...). Попробуйте ещё раз."
  done
  while true; do
    read -rp "    Ваш Telegram ID (только цифры, узнать у @userinfobot; несколько через запятую): " ADMIN_IDS </dev/tty
    ADMIN_IDS="${ADMIN_IDS// /}"
    [[ "$ADMIN_IDS" =~ ^[0-9]+(,[0-9]+)*$ ]] && break
    echo "    Нужны только цифры, например 123456789."
  done
  PG_PASS="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  umask 077
  cat > .env <<EOF
BOT_TOKEN=$BOT_TOKEN
ADMIN_IDS=$ADMIN_IDS
POSTGRES_PASSWORD=$PG_PASS
STAFF_CHAT_ID=
TZ=Europe/Moscow
EOF
  unset BOT_TOKEN PG_PASS
  echo "    .env создан (доступ только у root)"
else
  echo "==> 3/4 .env уже есть, оставляю как есть"
fi

echo "==> 4/4 Сборка и запуск (первый раз 1-3 минуты)"
docker compose up -d --build
sleep 10
docker compose ps
echo
echo "---- последние строки лога бота ----"
docker compose logs --tail 15 bot
echo
if docker compose logs bot 2>&1 | grep -q "Start polling"; then
  echo "ГОТОВО: бот запущен. Напишите ему /start в Telegram."
else
  echo "Бот ещё стартует или есть ошибка. Лог: cd $DIR && docker compose logs -f bot"
fi
