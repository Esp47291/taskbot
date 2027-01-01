#!/usr/bin/env bash
# Установка и обновление бота + Mini App на сервере (Ubuntu/Debian):
#   curl -fsSL https://raw.githubusercontent.com/Esp47291/taskbot/main/deploy.sh -o /tmp/deploy.sh && bash /tmp/deploy.sh
# Повторный запуск = обновление. Файл .env сохраняется. Другие проекты на сервере не трогаются:
# своя папка /opt/taskbot, свои контейнеры, отдельный сайт nginx только для домена Mini App.
set -euo pipefail

REPO="https://github.com/Esp47291/taskbot.git"
DIR="/opt/taskbot"
HOST_PORT=18088

if [ "$(id -u)" -ne 0 ]; then
  echo "Запустите от root: sudo bash $0"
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

echo "==> 1/5 git и Docker"
command -v git >/dev/null || pkg_install git
command -v curl >/dev/null || pkg_install curl
if ! command -v docker >/dev/null; then
  echo "    Docker не найден, ставлю (1-3 минуты)..."
  if ! curl -fsSL https://get.docker.com | sh; then
    echo "    Официальный установщик не подошёл, ставлю Docker из репозитория дистрибутива"
    pkg_install docker.io
  fi
fi
systemctl enable --now docker >/dev/null 2>&1 || true
if ! docker compose version >/dev/null 2>&1; then
  pkg_install docker-compose-plugin 2>/dev/null || pkg_install docker-compose-v2
fi

echo "==> 2/5 Код"
if [ -d "$DIR/.git" ]; then
  git -C "$DIR" fetch -q origin && git -C "$DIR" reset -q --hard origin/main
else
  git clone -q "$REPO" "$DIR"
fi
cd "$DIR"
echo "    версия: $(git log -1 --format='%h %s')"

envget() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- || true; }
envset() {
  if grep -qE "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else echo "$1=$2" >> .env; fi
}

if [ ! -f .env ]; then
  echo "==> 3/5 Настройка (.env)"
  while true; do
    read -rsp "    Токен бота от @BotFather (при вводе не отображается): " BOT_TOKEN </dev/tty; echo
    [[ "$BOT_TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]{30,}$ ]] && break
    echo "    Не похоже на токен (формат 123456789:AA...). Попробуйте ещё раз."
  done
  while true; do
    read -rp "    Ваш Telegram ID (цифры, узнать у @userinfobot; несколько через запятую): " ADMIN_IDS </dev/tty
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
  echo "==> 3/5 .env уже есть, оставляю"
fi
envset WEBAPP_HOST_PORT "$HOST_PORT"

echo "==> 4/5 Сборка и запуск бота"
docker compose up -d --build --remove-orphans
sleep 8

echo "==> 5/5 Домен и HTTPS для Mini App"
IP="$(curl -4 -fsS --max-time 8 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
DOMAIN="$(envget WEBAPP_DOMAIN)"
CANDIDATES=()
if [ -n "$DOMAIN" ]; then CANDIDATES+=("$DOMAIN"); fi
CANDIDATES+=("${IP//./-}.sslip.io" "${IP//./-}.nip.io")

if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q "Status: active"; then
  ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null
fi

port_busy() {
  if command -v ss >/dev/null; then ss -ltn "( sport = :$1 )" | tail -n +2 | grep -q .;
  else (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; fi
}

https_ok() { curl -fsS --max-time 10 "https://$1/health" >/dev/null 2>&1; }

nginx_site() {
  local domain="$1" conf
  if [ -d /etc/nginx/sites-available ] && grep -qs sites-enabled /etc/nginx/nginx.conf; then
    conf=/etc/nginx/sites-available/taskbot-miniapp.conf
  else
    conf=/etc/nginx/conf.d/taskbot-miniapp.conf
  fi
  cat > "$conf" <<EOF
# Mini App Taskbot (создано deploy.sh). Другие сайты не затрагивает.
server {
    listen 80;
    listen [::]:80;
    server_name $domain;
    client_max_body_size 12m;
    location / {
        proxy_pass http://127.0.0.1:$HOST_PORT;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 60s;
    }
}
EOF
  case "$conf" in /etc/nginx/sites-available/*) ln -sf "$conf" /etc/nginx/sites-enabled/taskbot-miniapp.conf ;; esac
  nginx -t >/dev/null 2>&1 && systemctl reload nginx
}

FINAL=""
if systemctl is-active --quiet nginx; then
  echo "    На сервере работает nginx: добавляю отдельный сайт для Mini App"
  command -v certbot >/dev/null || pkg_install certbot
  dpkg -s python3-certbot-nginx >/dev/null 2>&1 || pkg_install python3-certbot-nginx || true
  for d in "${CANDIDATES[@]}"; do
    if https_ok "$d"; then echo "    HTTPS для $d уже работает, сайт не трогаю"; FINAL="$d"; break; fi
    echo "    Пробую домен $d"
    nginx_site "$d" || { echo "    nginx -t не прошёл, пропускаю"; continue; }
    if https_ok "$d" || certbot --nginx -d "$d" --non-interactive --agree-tos --register-unsafely-without-email --redirect >/tmp/taskbot-certbot.log 2>&1; then
      sleep 2
      if https_ok "$d"; then FINAL="$d"; break; fi
    fi
    echo "    Сертификат для $d не получен (лог: /tmp/taskbot-certbot.log)"
  done
  envset COMPOSE_PROFILES ""
elif ! port_busy 80 && ! port_busy 443; then
  echo "    Порты 80/443 свободны: запускаю Caddy с автоматическим HTTPS"
  envset COMPOSE_PROFILES caddy
  for d in "${CANDIDATES[@]}"; do
    echo "    Пробую домен $d"
    envset WEBAPP_DOMAIN "$d"
    docker compose up -d caddy >/dev/null
    docker compose restart caddy >/dev/null
    for _ in $(seq 1 12); do https_ok "$d" && break; sleep 5; done
    if https_ok "$d"; then FINAL="$d"; break; fi
    echo "    Не вышло с $d, последние строки Caddy:"; docker compose logs --tail 5 caddy || true
  done
else
  echo "    Порты 80/443 заняты не nginx'ом. Mini App не публикую: бот работает на кнопках."
  echo "    Подскажите, что занимает порты: ss -ltnp | grep -E ':(80|443) '"
fi

if [ -n "$FINAL" ]; then
  envset WEBAPP_DOMAIN "$FINAL"
  envset WEBAPP_URL "https://$FINAL"
  docker compose up -d >/dev/null   # бот перезапустится с адресом Mini App и поставит кнопку «Открыть»
  sleep 6
fi

echo
docker compose ps
echo
echo "---- последние строки лога бота ----"
docker compose logs --tail 12 bot
echo
if docker compose logs bot 2>&1 | grep -q "Start polling"; then
  echo "ГОТОВО: бот запущен. Напишите ему /start в Telegram."
  if [ -n "$FINAL" ]; then
    echo "Mini App: https://$FINAL  (в чате бота кнопка «Открыть» внизу слева)"
  fi
else
  echo "Бот ещё стартует или есть ошибка. Лог: cd $DIR && docker compose logs -f bot"
fi
