#!/usr/bin/env bash
# Перенос ТАП-ТАП на другой сервер: бот, Mini App, база, фото и копии базы. Запускать от root.
# Старый сервер не видит новый (так бывает между Россией и заграницей) — перенос через твой компьютер:
#   на новом:      bash move.sh new-check   НОВЫЙ_IP  — проверка нового сервера, ничего не меняет
#   на новом:      bash move.sh new-prepare НОВЫЙ_IP  — Docker, код, образы, сайт и HTTPS; бот на старом работает
#   на старом:     bash move.sh old-pack    НОВЫЙ_IP  — бот останавливается, база и фото — в один файл
#   на компьютере: scp root@СТАРЫЙ_IP:/root/taskbot-move.tgz .  и  scp taskbot-move.tgz root@НОВЫЙ_IP:/root/
#   на новом:      bash move.sh new-start   НОВЫЙ_IP  — база и фото на место, запуск и проверка
#   на старом:     bash move.sh old-finish  НОВЫЙ_IP  — выключить старый  (или old-resume — вернуть как было)
# Со старого есть вход на новый по ssh — всё на старом: check НОВЫЙ_IP, go НОВЫЙ_IP [домен], back НОВЫЙ_IP.
# Адрес Mini App на новом по умолчанию tap-IP-через-дефисы.sslip.io (запасной nip.io), сертификат Let's Encrypt.
set -Eeuo pipefail

DIR=/opt/taskbot
REPO=https://github.com/Esp47291/taskbot.git
PORT=18088
TG_JS=https://telegram.org/js/telegram-web-app.js
BUNDLE=/root/taskbot-move.tgz     # база, фото, копии базы и .env — едут через компьютер
IMAGES=/root/taskbot-images.tgz   # запасной путь: образы со старого, если новый не скачает их сам
MIRRORS=(https://mirror.gcr.io https://dockerhub.timeweb.cloud)  # зеркала Docker Hub, если он не открывается
MODE="${1:-}"
NEW="${2:-}"
DOMAIN="${3:-}"

usage() { sed -n '2,11p' "$0"; exit 1; }
case "$MODE" in
  check|go|back|old-pack|old-resume|old-finish|old-images) SIDE=old ;;
  new-check|new-prepare|new-start) SIDE=new ;;
  *) usage ;;
esac
[ -n "$NEW" ] || usage
[[ "$NEW" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || { echo "НОВЫЙ_IP — адрес вида 78.140.241.165"; exit 1; }
DOMAINS=("$DOMAIN")
if [ -z "$DOMAIN" ]; then DOMAINS=("tap-${NEW//./-}.sslip.io" "tap-${NEW//./-}.nip.io"); DOMAIN="${DOMAINS[0]}"; fi
[[ "$DOMAIN" =~ ^[a-z0-9.-]+$ ]] || { echo "Домен — маленькие латинские буквы, цифры, точки и дефисы"; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "Запустите от root"; exit 1; }
if [ "$SIDE" = old ]; then
  [ -f "$DIR/docker-compose.yml" ] || { echo "Нет $DIR: режим $MODE запускают на старом сервере, где сейчас работает бот"; exit 1; }
  cd "$DIR"
fi

SSHO=(-o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=20 -o ServerAliveCountMax=6 -o StrictHostKeyChecking=accept-new)
RSH="ssh ${SSHO[*]}"
PROJ="$(cd "$DIR" 2>/dev/null && docker compose config 2>/dev/null | awk '/^name:/{print $2; exit}' || true)"
PROJ="${PROJ:-$(basename "$DIR")}"

on_new() { ssh "${SSHO[@]}" "root@$NEW" "$@"; }
SSH_ERR=""
ssh_ok() {
  local err
  if err="$(ssh "${SSHO[@]}" "root@$NEW" true 2>&1)"; then return 0; fi
  SSH_ERR="$(printf '%s\n' "$err" | grep -v 'Permanently added' | tail -1)"
  return 1
}
ssh_help() {
  bad "нет: ${SSH_ERR:-без ответа}"
  case "$SSH_ERR" in
    *"Permission denied"*) key_help ;;
    *)
      echo "    Старый сервер не достучался до нового по SSH (порт 22): это сеть, а не ключ."
      echo "    Переносим через компьютер: на новом сервере bash move.sh new-check $NEW (подробности — bash move.sh)."
      ;;
  esac
}
# скрипт со stdin выполняется на новом сервере с нашими переменными: по ssh (check/go) или прямо здесь (new-*)
# сначала читаем его целиком, потом выполняем с пустым stdin: при «bash -s» команда внутри (docker compose exec -T)
# забирала остаток скрипта себе, и он молча обрывался «успехом» — база пустая, бот не запущен
WHOLE='s="$(cat)"; exec bash -c "$s" </dev/null'
remote() { on_new "DIR='$DIR' PORT='$PORT' DOMAIN='$DOMAIN' PROJ='$PROJ' bash -c '$WHOLE'"; }
here() { DIR="$DIR" PORT="$PORT" DOMAIN="$DOMAIN" PROJ="$PROJ" bash -c "$WHOLE"; }
run_new() { if [ "$SIDE" = new ]; then here; else remote; fi; }
say() { printf '\n==> %s\n' "$*"; }
ok() { printf '    ✓ %s\n' "$*"; }
bad() { printf '    ✗ %s\n' "$*"; }
envget() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- || true; }
running() { docker compose ps --status running --services 2>/dev/null | grep -qx "$1"; }
vol() { docker volume inspect -f '{{.Mountpoint}}' "${PROJ}_$1"; }
now_utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }
# ждём строку aiogram «Run polling for bot» — значит, бот достучался до Telegram
polling_here() {
  local since="$1"
  for _ in $(seq 1 45); do
    docker compose logs --since "$since" bot 2>&1 | grep -q "Run polling for bot" && return 0
    sleep 2
  done
  return 1
}
# сайт nginx старого Mini App (его сделал deploy.sh), настоящий путь файла
old_site() {
  grep -ls "proxy_pass http://127.0.0.1:$PORT;" /etc/nginx/sites-enabled/* /etc/nginx/conf.d/*.conf 2>/dev/null \
    | head -1 | xargs -r readlink -f || true
}
my_ip() { curl -4 -fsS -m 8 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}'; }
# свежая копия скрипта Telegram для Mini App — рядом с фото: новому серверу telegram.org может быть не открыт
seed_tg_js() {
  local src="$1"
  if curl -fsS -m 20 "$TG_JS" -o "$src/tg-web-app.js.tmp" && [ "$(stat -c%s "$src/tg-web-app.js.tmp")" -gt 10000 ]; then
    mv "$src/tg-web-app.js.tmp" "$src/tg-web-app.js"
    chown --reference="$src" "$src/tg-web-app.js"
    ok "скрипт Telegram для Mini App положен рядом с фото"
  else
    rm -f "$src/tg-web-app.js.tmp"
  fi
}

key_help() {
  cat <<EOF
    Со старого сервера нет входа на новый по ключу. Сделай так:
    1) здесь, на старом:
       test -f ~/.ssh/id_ed25519 || ssh-keygen -t ed25519 -N '' -q -f ~/.ssh/id_ed25519; cat ~/.ssh/id_ed25519.pub
    2) на новом — строку, которую показал пункт 1, в конец файла ключей:
       echo 'СТРОКА_ИЗ_ПУНКТА_1' >> ~/.ssh/authorized_keys
    Это открытый ключ, его можно копировать. Потом снова: bash $0 check $NEW
EOF
}

# ================================================================== скрипты для нового сервера
# проверка: ничего не меняет
new_check_sh() {
  cat <<'EOS'
set +e
. /etc/os-release 2>/dev/null
echo "    $PRETTY_NAME · $(nproc) CPU · RAM $(free -m | awk '/^Mem:/{print $2" МБ, доступно "$7" МБ"}') · диск свободно $(df -h / | awk 'NR==2{print $4}')"
if command -v docker >/dev/null; then
  echo "    Docker: $(docker --version 2>/dev/null | cut -d, -f1) · compose: $(docker compose version --short 2>/dev/null || echo нет)"
  docker ps --format '      контейнер {{.Names}} ({{.Image}})' 2>/dev/null
else
  echo "    Docker: не стоит — поставлю из репозитория системы"
  apt-cache policy docker.io docker-compose-v2 2>/dev/null | awk '/^[a-z]/{p=$1} /Candidate/{print "      в репозитории " p " " $2}'
fi
echo "    rsync: $(command -v rsync >/dev/null && echo есть || echo 'нет — поставлю')"
if systemctl is-active --quiet nginx 2>/dev/null; then echo "    nginx: работает ($(nginx -v 2>&1 | cut -d/ -f2))"; else echo "    nginx: НЕ работает"; fi
grep -qs 'sites-enabled' /etc/nginx/nginx.conf && echo "    nginx.conf подключает sites-enabled" || echo "    nginx.conf без sites-enabled"
echo "    nginx — файл, порт, имя сайта:"
nginx -T 2>/dev/null | awk '/^# configuration file /{f=$4; sub(/:$/,"",f)} /^[ \t]*(listen|server_name|proxy_pass|ssl_preread|stream)[ \t;{]/{l=$0; gsub(/^[ \t]+|[ \t]+$/,"",l); print "      " f "  " l}' | awk '!seen[$0]++' | head -70
grep -rqs ssl_preread /etc/nginx && echo "    ! nginx делит порт 443 по имени сайта (ssl_preread)"
if command -v certbot >/dev/null; then
  echo "    certbot: $(certbot --version 2>&1 | awk '{print $2}'), плагин nginx: $(python3 -c 'import certbot_nginx' 2>/dev/null && echo есть || echo нет)"
else
  echo "    certbot: нет — поставлю"
fi
ls /etc/letsencrypt/live 2>/dev/null | grep -v README | sed 's/^/      сертификат: /'
echo "    занятые порты:"
ss -ltnp 2>/dev/null | awk 'NR>1{print $4, $6}' | sed -E 's/users:\(\("([^"]+)".*/\1/' | sort -u | head -25 | sed 's/^/      /'
echo "    /etc/hosts про Telegram: $(grep -i telegram /etc/hosts | tr -s ' \t' ' ' | paste -sd ';' -)"
echo "    $DOMAIN → $(getent ahostsv4 "$DOMAIN" | awk 'NR==1{print $1}')"
for u in https://api.telegram.org/ https://telegram.org/js/telegram-web-app.js https://registry-1.docker.io/v2/ https://mirror.gcr.io/v2/ https://dockerhub.timeweb.cloud/v2/ https://pypi.org/simple/aiogram/ https://files.pythonhosted.org/ https://github.com/; do
  c="$(curl -sS -m 12 -o /dev/null -w '%{http_code}' "$u" 2>/dev/null)"
  echo "      $u → ${c:-нет ответа}"
done
ifs="$(ip -o link show 2>/dev/null | awk -F': ' '{print $2}' | cut -d@ -f1 | grep -E '^(wg|awg|tun|tap|xray|sing|amn)' | paste -sd ' ' -)"
[ -n "$ifs" ] && echo "    ! VPN-интерфейсы: $ifs"
echo "    iptables FORWARD: $(iptables -S FORWARD 2>/dev/null | head -1)"
[ -d "$DIR" ] && echo "    ! папка $DIR уже есть: $(ls -A "$DIR" | head -6 | paste -sd ' ' -)"
exit 0
EOS
}

# готов ли новый сервер принять бота; ничего не меняет
new_preflight_sh() {
  cat <<'EOS'
set -e
systemctl is-active --quiet nginx || { echo "    ✗ на новом сервере не работает nginx"; exit 1; }
if grep -rqs ssl_preread /etc/nginx; then echo "    ✗ nginx на новом делит порт 443 по имени сайта — сайт надо добавить вручную, напиши Claude"; exit 1; fi
free_mb="$(df -Pm / | awk 'NR==2{print $4}')"
[ "$free_mb" -gt 3000 ] || { echo "    ✗ на новом мало места: $free_mb МБ"; exit 1; }
if command -v docker >/dev/null && [ -n "$(docker ps -q --filter "label=com.docker.compose.project=$PROJ" --filter label=com.docker.compose.service=bot 2>/dev/null)" ]; then
  echo "    ✗ на новом ТАП-ТАП уже запущен — повторный перенос затёр бы его данные"; exit 1
fi
if ss -ltn 2>/dev/null | awk 'NR>1{print $4}' | grep -qE "[:.]$PORT\$"; then echo "    ✗ на новом занят порт $PORT"; exit 1; fi
echo "    ✓ новый сервер готов"
EOS
}

# Docker, docker compose, rsync, git, certbot — из репозитория системы
new_packages_sh() {
  cat <<'EOS'
set -e
export DEBIAN_FRONTEND=noninteractive
need=""
command -v docker >/dev/null || need="docker.io"
docker compose version >/dev/null 2>&1 || need="$need docker-compose-v2"
command -v rsync >/dev/null || need="$need rsync"
command -v git >/dev/null || need="$need git"
command -v certbot >/dev/null || need="$need certbot"
python3 -c 'import certbot_nginx' 2>/dev/null || need="$need python3-certbot-nginx"
if [ -n "$need" ]; then
  echo "    ставлю:$need (1–3 минуты)"
  apt-get update -qq >/dev/null
  apt-get install -y -qq $need >/dev/null
fi
docker compose version >/dev/null 2>&1 || apt-get install -y -qq docker-compose-plugin >/dev/null 2>&1 || true
docker buildx version >/dev/null 2>&1 || apt-get install -y -qq docker-buildx >/dev/null 2>&1 || true
systemctl enable --now containerd docker.socket docker >/dev/null 2>&1 || true
docker compose version >/dev/null 2>&1 || { echo "    ✗ не удалось поставить docker compose"; exit 1; }
# на Ubuntu 26.04 docker.socket при установке стартует раньше, чем появляется группа docker, — второй запуск проходит
if ! docker info >/dev/null 2>&1; then
  systemctl reset-failed docker.socket docker >/dev/null 2>&1 || true
  systemctl restart docker.socket docker >/dev/null 2>&1 || true
  sleep 3
fi
if ! docker info >/dev/null 2>&1; then
  echo "    ✗ Docker установлен, но не запускается. Причина — ниже, пришли её Claude:"
  echo "      виртуализация: $(systemd-detect-virt 2>/dev/null) · ядро $(uname -r) · cgroup $(stat -fc %T /sys/fs/cgroup 2>/dev/null)"
  for u in containerd docker.socket docker; do echo "      $u: $(systemctl is-active "$u" 2>/dev/null)"; done
  journalctl -b -u containerd -u docker.socket -u docker --no-pager -n 25 2>/dev/null | tail -25 | cut -c1-220 | sed 's/^/      /'
  exit 1
fi
echo "    ✓ $(docker --version | cut -d, -f1), compose $(docker compose version --short) — работает"
EOS
}

# сайт nginx и сертификат для $DOMAIN; другие сайты не трогает
new_site_sh() {
  cat <<'EOS'
set -e
export DEBIAN_FRONTEND=noninteractive
if ! command -v certbot >/dev/null || ! python3 -c 'import certbot_nginx' 2>/dev/null; then
  apt-get update -qq >/dev/null && apt-get install -y -qq certbot python3-certbot-nginx >/dev/null
fi
# проверяем сам сервер, без DNS: SNI = наш домен, соединение — на 127.0.0.1
tls() { curl -sS -m 15 --resolve "$DOMAIN:443:127.0.0.1" -o /dev/null "https://$DOMAIN/" 2>/dev/null; }
# там же, где его ищет deploy.sh: sites-available, если nginx их подключает, иначе conf.d
if [ -d /etc/nginx/sites-available ] && grep -qs sites-enabled /etc/nginx/nginx.conf; then
  conf=/etc/nginx/sites-available/taskbot-miniapp.conf; link=/etc/nginx/sites-enabled/taskbot-miniapp.conf
else
  conf=/etc/nginx/conf.d/taskbot-miniapp.conf; link=""
fi
if ! grep -qs "server_name $DOMAIN;" "$conf"; then
  cat > "$conf" <<EOF
# Mini App ТАП-ТАП (создано move.sh). Другие сайты не затрагивает.
server {
    listen 80;
    server_name $DOMAIN;
    client_max_body_size 12m;
    location / {
        proxy_pass http://127.0.0.1:$PORT;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 60s;
    }
}
EOF
  [ -z "$link" ] || ln -sf "$conf" "$link"
  if ! nginx -t -q 2>/dev/null; then
    nginx -t 2>&1 | tail -3 | sed 's/^/      /'
    rm -f "$conf"; [ -z "$link" ] || rm -f "$link"
    echo "    ✗ nginx не принял сайт — убрал его, остальные сайты не тронуты"
    exit 1
  fi
  systemctl reload nginx
fi
# TLS без ошибки = сертификат есть (ответ 502 нормален: бот здесь ещё не запущен)
if tls; then
  echo "    ✓ сертификат для $DOMAIN уже есть"
elif certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos --register-unsafely-without-email --redirect >/tmp/taskbot-certbot.log 2>&1 \
     && sleep 2 && tls; then
  echo "    ✓ сертификат Let's Encrypt для $DOMAIN выпущен, продлевается сам"
else
  echo "    ✗ сертификат для $DOMAIN не выпущен:"
  grep -iE 'error|detail|limit|timeout' /tmp/taskbot-certbot.log | tail -4 | sed 's/^/      /'
  exit 1
fi
EOS
}

# .env под новый сервер и контейнеры (без запуска); сам .env уже на месте
new_env_sh() {
  cat <<'EOS'
set -e
cd "$DIR"
envset() { if grep -qE "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else echo "$1=$2" >> .env; fi; }
envset WEBAPP_URL "https://$DOMAIN"
envset WEBAPP_DOMAIN "$DOMAIN"
envset WEBAPP_HOST_PORT "$PORT"
envset COMPOSE_PROFILES ""
tgip="$(awk '$2=="api.telegram.org"{print $1; exit}' /etc/hosts)"
if [ -n "$tgip" ]; then
  envset COMPOSE_FILE "docker-compose.yml:docker-compose.ru.yml"
  envset TG_API_IP "$tgip"
  echo "    ✓ Telegram API для бота — по адресу $tgip, как в /etc/hosts сервера"
fi
chmod 600 .env
out="$(docker compose up --no-start --no-build 2>&1)" || { echo "$out" | tail -5 | sed 's/^/      /'; exit 1; }
echo "    ✓ контейнеры созданы, Mini App будет на https://$DOMAIN"
EOS
}

# база из move/taskbot.dump, запуск, проверка: бот подключился к Telegram и Mini App отвечает
new_restore_sh() {
  cat <<'EOS'
set -e
cd "$DIR"
docker compose up -d --no-build db >/dev/null 2>&1
# по TCP отвечает только настоящий сервер, а не временный на время первой настройки базы
for _ in $(seq 1 60); do docker compose exec -T db pg_isready -h 127.0.0.1 -U taskbot -d taskbot -q 2>/dev/null && break; sleep 2; done
docker compose exec -T db pg_isready -h 127.0.0.1 -U taskbot -d taskbot -q || { echo "    ✗ база на новом не поднялась"; docker compose logs --tail 15 db | sed 's/^/      /'; exit 1; }
if ! docker compose exec -T db pg_restore -U taskbot -d taskbot --clean --if-exists --no-owner --no-privileges < move/taskbot.dump 2>/tmp/taskbot-restore.log; then
  echo "    ✗ база не восстановилась:"; tail -5 /tmp/taskbot-restore.log | sed 's/^/      /'; exit 1
fi
echo "    ✓ база на новом: пользователей $(docker compose exec -T db psql -U taskbot -d taskbot -tAc 'select count(*) from users')"
since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
docker compose up -d --no-build >/dev/null 2>&1
for _ in $(seq 1 60); do docker compose logs --since "$since" bot 2>&1 | grep -q "Run polling for bot" && break; sleep 2; done
if ! docker compose logs --since "$since" bot 2>&1 | grep -q "Run polling for bot"; then
  echo "    ✗ бот на новом сервере не подключился к Telegram:"; docker compose logs --tail 15 bot | sed 's/^/      /'; exit 1
fi
echo "    ✓ бот на новом сервере подключился к Telegram"
curl -fsS -m 10 -o /dev/null "http://127.0.0.1:$PORT/health" || { echo "    ✗ Mini App на новом не отвечает"; exit 1; }
if curl -fsS -m 15 --resolve "$DOMAIN:443:127.0.0.1" -o /dev/null "https://$DOMAIN/health"; then echo "    ✓ https://$DOMAIN открывается"
else echo "    ! https://$DOMAIN с самого сервера не открылся — проверь с телефона"; fi
EOS
}

# сайт и сертификат: свой домен или tap-IP.sslip.io, потом запасной nip.io
pick_domain() {
  local d
  for d in "${DOMAINS[@]}"; do
    DOMAIN="$d"
    echo "    пробую $DOMAIN"
    if new_site_sh | run_new; then return 0; fi
  done
  return 1
}

# ================================================================== check / go / back (есть ssh со старого на новый)
do_check() {
  say "Старый сервер (этот)"
  echo "    $(. /etc/os-release && echo "$PRETTY_NAME") · диск свободно $(df -h / | awk 'NR==2{print $4}')"
  echo "    код: $(git log -1 --format='%h %s' 2>/dev/null | cut -c1-70)"
  echo "    контейнеры: $(docker compose ps --format '{{.Service}}={{.State}}' 2>/dev/null | paste -sd ' ' -)"
  echo "    WEBAPP_URL=$(envget WEBAPP_URL) · COMPOSE_PROFILES=$(envget COMPOSE_PROFILES)"
  if running db; then
    echo "    база: $(docker compose exec -T db psql -U taskbot -d taskbot -tAc "select pg_size_pretty(pg_database_size('taskbot'))" 2>/dev/null)"
  fi
  echo "    фото и файлы: $(du -sh "$(vol botdata)" 2>/dev/null | cut -f1) · копии базы: $(du -sh backups 2>/dev/null | cut -f1)"
  echo "    образы: $(docker compose config --images 2>/dev/null | sort -u | paste -sd ' ' -)"
  echo "    rsync: $(command -v rsync >/dev/null && echo есть || echo 'нет — поставлю')"
  if curl -fsS -m 15 -o /dev/null "$TG_JS"; then ok "telegram.org открывается — скрипт Mini App возьмём отсюда"; else bad "telegram.org отсюда не открывается"; fi
  local f; f="$(old_site)"
  echo "    сайт nginx старого Mini App: ${f:-не найден}"

  say "Вход на новый сервер $NEW"
  if ! ssh_ok; then ssh_help; return 1; fi
  ok "ssh root@$NEW по ключу работает"

  say "Новый сервер $NEW"
  new_check_sh | remote
  say "Готово"
  echo "    Пришли этот вывод Claude целиком. Если всё в порядке, следующий шаг: bash $0 go $NEW"
}

rollback_here() {
  bad "на новом сервере не получилось — возвращаю бота сюда, на старый"
  on_new "cd $DIR && docker compose stop bot watchdog backup >/dev/null 2>&1" || true
  resume_here
  echo "    Пришли этот вывод Claude — разберёмся и повторим."
}

resume_here() {
  local since; since="$(now_utc)"
  docker compose up -d >/dev/null 2>&1 || true
  if polling_here "$since"; then ok "бот снова работает здесь, на старом сервере; ничего не потерялось"
  else bad "бот здесь не поднялся — посмотри: cd $DIR && docker compose logs --tail 30 bot"; fi
}

redirect_old() {
  local f; f="$(old_site)"
  [ -n "$f" ] || return 0
  [ -f "$f.before-move" ] || cp "$f" "$f.before-move"
  sed -i "s#proxy_pass http://127.0.0.1:$PORT;#return 301 https://$DOMAIN\$request_uri;#" "$f"
  if nginx -t -q 2>/dev/null && systemctl reload nginx; then
    ok "старый адрес Mini App ведёт на новый (для старых кнопок в чатах)"
  else
    cp "$f.before-move" "$f"; nginx -t -q 2>/dev/null && systemctl reload nginx || true
    bad "перенаправление со старого адреса не встало — не страшно, кнопка в боте уже новая"
  fi
}

unredirect_old() {
  local b
  for b in /etc/nginx/sites-available/*.before-move /etc/nginx/conf.d/*.before-move; do
    [ -f "$b" ] || continue
    cp "$b" "${b%.before-move}" && rm -f "$b"
  done
  if nginx -t -q 2>/dev/null; then systemctl reload nginx || true; fi
}

after_move() {
  cat <<EOF

ГОТОВО: ТАП-ТАП работает на новом сервере $NEW.
  Mini App: https://$DOMAIN — кнопка «Открыть» в боте уже ведёт туда.
  Агент автопроверки на компьютере: поменяй адрес сервера на https://$DOMAIN
  Обновления теперь запускать на новом сервере:
    ssh root@$NEW
    cd $DIR && curl -fsSL https://raw.githubusercontent.com/Esp47291/taskbot/main/deploy.sh -o /tmp/deploy.sh && bash /tmp/deploy.sh
EOF
}

build_here() {
  git fetch -q origin && git reset -q --hard origin/main
  ok "версия $(git log -1 --format='%h %s' | cut -c1-60)"
  docker compose build -q bot watchdog
  ok "образы собраны"
}

images_here() {
  local imgs=()
  mapfile -t imgs < <(docker compose config --images | grep -v '^caddy' | sort -u)
  if docker image inspect python:3.12-slim >/dev/null 2>&1; then imgs+=(python:3.12-slim); fi  # для будущих обновлений без Docker Hub
  printf '%s\n' "${imgs[@]}"
}

do_go() {
  say "1/8 Проверка"
  running bot || { bad "бот на этом сервере не запущен: переносить нечего или он уже перенесён (docker compose ps)"; exit 1; }
  [ -f .env ] || { bad "нет $DIR/.env"; exit 1; }
  ssh_ok || { ssh_help; exit 1; }
  new_preflight_sh | remote || { bad "новый сервер не готов — ничего не менял, бот работает здесь"; exit 1; }
  if ! command -v rsync >/dev/null; then
    { apt-get update -qq && apt-get install -y -qq rsync; } >/dev/null 2>&1 || { bad "не смог поставить rsync здесь"; exit 1; }
  fi

  say "2/8 Свежий код и образы здесь (бот пока работает)"
  build_here

  say "3/8 Docker на новом сервере"
  new_packages_sh | remote

  say "4/8 Образы → новый сервер (несколько минут, бот пока работает)"
  local imgs=()
  mapfile -t imgs < <(images_here)
  echo "    ${imgs[*]}"
  docker save "${imgs[@]}" | gzip -1 | on_new "gunzip | docker load -q" | sed 's/^/    /'

  say "5/8 Файлы проекта → новый сервер"
  on_new "mkdir -p '$DIR'"
  rsync -a --delete --exclude 'move/' -e "$RSH" "$DIR/" "root@$NEW:$DIR/"
  ok "код, .env и копии базы скопированы"

  say "6/8 Адрес и HTTPS на новом сервере"
  pick_domain || { bad "HTTPS на новом не настроился — бот работает здесь, ничего не потерялось. Пришли вывод Claude"; exit 1; }
  new_env_sh | remote

  local src dst
  src="$(vol botdata)"
  dst="$(on_new "docker volume inspect -f '{{.Mountpoint}}' ${PROJ}_botdata")"
  seed_tg_js "$src"
  rsync -a --numeric-ids -e "$RSH" "$src/" "root@$NEW:$dst/"
  ok "фото и файлы скопированы (первый проход)"

  say "7/8 Переключение: бот не отвечает 1–3 минуты"
  local t0=$SECONDS
  docker compose stop bot watchdog backup >/dev/null 2>&1 || true
  ok "бот на старом сервере остановлен"
  mkdir -p move && chmod 700 move
  if ! docker compose exec -T db pg_dump -U taskbot -d taskbot -Fc > move/taskbot.dump; then
    bad "копия базы не снялась"; rollback_here; exit 1
  fi
  ok "копия базы: $(du -h move/taskbot.dump | cut -f1)"
  if ! rsync -a --numeric-ids --delete -e "$RSH" "$src/" "root@$NEW:$dst/" \
     || ! rsync -a -e "$RSH" move/ "root@$NEW:$DIR/move/" \
     || ! rsync -a -e "$RSH" backups/ "root@$NEW:$DIR/backups/"; then
    rollback_here; exit 1
  fi
  ok "последние файлы и база скопированы"
  if ! new_restore_sh | remote; then rollback_here; exit 1; fi
  ok "бот молчал $((SECONDS - t0)) с"

  say "8/8 Старый сервер: ТАП-ТАП выключен, чтобы не было двух ботов"
  docker compose down >/dev/null 2>&1 || true
  ok "контейнеры здесь остановлены; база и фото остались здесь копией на момент переноса"
  redirect_old
  after_move
  echo "  Вернуть как было: bash $0 back $NEW"
}

do_back() {
  say "Возвращаю ТАП-ТАП на этот сервер"
  if running bot; then ok "бот здесь уже работает"; exit 0; fi
  if on_new "cd '$DIR' && docker compose stop bot watchdog backup" >/dev/null 2>&1; then
    ok "на новом сервере бот остановлен"
  else
    bad "не смог остановить бота на $NEW. Останови его там сам (ssh root@$NEW, cd $DIR && docker compose stop), потом повтори"
    exit 1
  fi
  unredirect_old
  resume_here
  echo "    Всё, что появилось на новом сервере после переноса (отчёты, задания, выплаты), осталось там, в этой базе этого нет."
}

# ================================================================== перенос через компьютер
do_new_check() {
  say "Новый сервер $NEW (этот)"
  new_check_sh | here
  say "Готово"
  echo "    Пришли этот вывод Claude целиком — ничего не менялось."
}

# образы: из файла со старого сервера, иначе скачать (при необходимости через зеркало) и собрать здесь
new_images() {
  if [ -f "$IMAGES" ]; then
    echo "    беру образы из $IMAGES"
    gunzip -c "$IMAGES" | docker load -q | sed 's/^/    /'
    docker image inspect "${PROJ}-bot" "${PROJ}-watchdog" postgres:16-alpine >/dev/null 2>&1 || { bad "в файле нет нужных образов"; return 1; }
    return 0
  fi
  docker info >/dev/null 2>&1 || { bad "Docker здесь не запущен — образы скачивать некуда"; return 1; }
  local img mirrors_on=0
  for img in postgres:16-alpine python:3.12-slim; do
    if docker image inspect "$img" >/dev/null 2>&1; then continue; fi
    if timeout 600 docker pull -q "$img" >/dev/null 2>&1; then ok "скачан $img"; continue; fi
    if [ "$mirrors_on" -eq 0 ]; then
      echo "    Docker Hub не отдал $img — включаю зеркала: ${MIRRORS[*]}"
      python3 - "${MIRRORS[@]}" <<'PY'
import json, os, sys
p = "/etc/docker/daemon.json"
cfg = {}
if os.path.exists(p):
    try:
        cfg = json.load(open(p, encoding="utf-8"))
    except ValueError:
        cfg = {}
mirrors = cfg.get("registry-mirrors", [])
for u in sys.argv[1:]:
    if u not in mirrors:
        mirrors.append(u)
cfg["registry-mirrors"] = mirrors
os.makedirs("/etc/docker", exist_ok=True)
json.dump(cfg, open(p, "w", encoding="utf-8"), indent=2)
PY
      systemctl restart docker || { bad "Docker не перезапустился после настройки зеркал"; return 1; }
      mirrors_on=1
    fi
    if timeout 600 docker pull -q "$img" >/dev/null 2>&1; then ok "скачан $img через зеркало"; continue; fi
    bad "$img не скачивается ни напрямую, ни через зеркала"
    return 1
  done
  echo "    собираю образ бота (нужен PyPI, 1–3 минуты)"
  if ! docker build -q -t "${PROJ}-bot" -t "${PROJ}-watchdog" "$DIR" >/tmp/taskbot-build.log 2>&1; then
    bad "образ бота не собрался:"; tail -5 /tmp/taskbot-build.log | sed 's/^/      /'
    return 1
  fi
  ok "образ бота собран"
}

# 1 ГБ памяти без подкачки: сборка или всплеск у бота могут вытолкнуть соседей (магазин, nginx) — даём 1 ГБ подкачки
add_swap() {
  local mem swap
  mem="$(awk '/^MemTotal:/{print int($2/1024)}' /proc/meminfo)"
  swap="$(awk '/^SwapTotal:/{print int($2/1024)}' /proc/meminfo)"
  if [ "$mem" -ge 1500 ] || [ "$swap" -ge 512 ]; then return 0; fi
  if [ ! -f /swapfile ]; then
    dd if=/dev/zero of=/swapfile bs=1M count=1024 status=none
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
  fi
  if swapon /swapfile 2>/dev/null || swapon --show=NAME --noheadings 2>/dev/null | grep -qx /swapfile; then
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
    echo 'vm.swappiness=10' > /etc/sysctl.d/99-taskbot-swap.conf
    sysctl -q -p /etc/sysctl.d/99-taskbot-swap.conf || true
    ok "памяти ${mem} МБ — добавил подкачку 1 ГБ (/swapfile), чтобы бот и сборка не теснили магазин и сайты"
  else
    rm -f /swapfile
    echo "    ! подкачку включить не дали (так бывает на некоторых VPS) — продолжаю без неё"
  fi
}

do_new_prepare() {
  say "1/5 Проверка"
  new_preflight_sh | here || { bad "сервер не готов — ничего не менял"; exit 1; }
  add_swap

  say "2/5 Программы: Docker, git, certbot"
  new_packages_sh | here

  say "3/5 Код"
  if [ -d "$DIR/.git" ]; then git -C "$DIR" fetch -q origin && git -C "$DIR" reset -q --hard origin/main
  else git clone -q "$REPO" "$DIR"; fi
  ok "версия $(git -C "$DIR" log -1 --format='%h %s' | cut -c1-60)"

  say "4/5 Образы"
  if ! new_images; then
    cat <<EOF
    Запасной путь — образы со старого сервера через компьютер:
      на старом:     bash /tmp/move.sh old-images $NEW
      на компьютере: scp root@СТАРЫЙ_IP:$IMAGES .   и   scp taskbot-images.tgz root@$NEW:/root/
      здесь снова:   bash /tmp/move.sh new-prepare $NEW
EOF
    exit 1
  fi

  say "5/5 Адрес и HTTPS"
  pick_domain || { bad "HTTPS не настроился. Пришли вывод Claude"; exit 1; }
  mkdir -p "$DIR/move" && chmod 700 "$DIR/move" && echo "$DOMAIN" > "$DIR/move/domain"

  cat <<EOF

НОВЫЙ СЕРВЕР ГОТОВ. Бот пока работает на старом.
Дальше, когда удобно (бот замолчит минут на 5–10):
  1) на старом:     curl -fsSL https://raw.githubusercontent.com/Esp47291/taskbot/main/move.sh -o /tmp/move.sh && bash /tmp/move.sh old-pack $NEW
  2) на компьютере: две команды scp, их покажет шаг 1
  3) здесь:         bash /tmp/move.sh new-start $NEW
EOF
}

do_old_pack() {
  say "1/3 Проверка"
  running bot || { bad "бот здесь не запущен — упаковывать нечего. Вернуть его: bash $0 old-resume $NEW"; exit 1; }
  [ -f .env ] || { bad "нет $DIR/.env"; exit 1; }
  local src; src="$(vol botdata)"
  seed_tg_js "$src"

  say "2/3 Бот здесь останавливается до запуска на новом сервере"
  docker compose stop bot watchdog backup >/dev/null 2>&1 || true
  trap 'bad "упаковка оборвалась — бот здесь остановлен. Запусти его: bash $0 old-resume $NEW"' ERR
  mkdir -p move && chmod 700 move
  if ! docker compose exec -T db pg_dump -U taskbot -d taskbot -Fc > move/taskbot.dump; then
    bad "копия базы не снялась — запускаю бота обратно"; resume_here; exit 1
  fi
  ok "копия базы: $(du -h move/taskbot.dump | cut -f1)"

  say "3/3 Один файл для переноса"
  local tmp=/root/taskbot-move
  rm -rf "$tmp"; mkdir -p "$tmp/botdata" "$tmp/backups"; chmod 700 "$tmp"
  cp .env "$tmp/env"
  cp move/taskbot.dump "$tmp/"
  [ -d backups ] && cp -a backups/. "$tmp/backups/"
  cp -a "$src/." "$tmp/botdata/"
  (umask 077 && tar --numeric-owner -czf "$BUNDLE" -C /root taskbot-move)
  rm -rf "$tmp"
  ok "$BUNDLE — $(du -h "$BUNDLE" | cut -f1)"
  cat <<EOF

БОТ ЗДЕСЬ ОСТАНОВЛЕН. Дальше:
  1) на компьютере (cmd или PowerShell), первая команда — с VPN, если без него этот сервер не открывается:
       scp root@$(my_ip):$BUNDLE .
       scp taskbot-move.tgz root@$NEW:/root/
  2) на новом сервере:  bash /tmp/move.sh new-start $NEW
  В файле база и настройки бота — после переноса удали его с компьютера: del taskbot-move.tgz
  Передумал — бот здесь запускается обратно: bash $0 old-resume $NEW
EOF
}

do_new_start() {
  [ -f "$BUNDLE" ] || { bad "нет $BUNDLE — скопируй его с компьютера: scp taskbot-move.tgz root@$NEW:/root/"; exit 1; }
  [ -f "$DIR/docker-compose.yml" ] || { bad "сначала: bash /tmp/move.sh new-prepare $NEW"; exit 1; }
  docker image inspect "${PROJ}-bot" "${PROJ}-watchdog" >/dev/null 2>&1 || { bad "нет образов бота — сначала: bash /tmp/move.sh new-prepare $NEW"; exit 1; }
  if [ -f "$DIR/move/domain" ]; then DOMAIN="$(cat "$DIR/move/domain")"; fi
  cd "$DIR"

  say "1/3 Файлы на место"
  new_preflight_sh | here || { bad "сервер не готов — ничего не менял. На старом верни бота: bash /tmp/move.sh old-resume $NEW"; exit 1; }
  trap 'bad "перенос оборвался — здесь бот не запущен. На старом верни бота: bash /tmp/move.sh old-resume $NEW и пришли вывод Claude"' ERR
  rm -rf /root/taskbot-move
  tar --numeric-owner -xzf "$BUNDLE" -C /root
  install -m 600 /root/taskbot-move/env .env
  mkdir -p move backups && chmod 700 move
  cp /root/taskbot-move/taskbot.dump move/
  cp -a /root/taskbot-move/backups/. backups/
  new_env_sh | here
  local dst; dst="$(vol botdata)"
  cp -a /root/taskbot-move/botdata/. "$dst/"
  ok "настройки, фото и копии базы на месте"

  say "2/3 База и запуск"
  if ! new_restore_sh | here; then
    docker compose stop bot watchdog backup >/dev/null 2>&1 || true
    bad "на новом не запустилось — здесь бот остановлен, два бота не будет"
    echo "    На старом сервере верни бота: bash /tmp/move.sh old-resume $NEW — и пришли этот вывод Claude."
    exit 1
  fi
  rm -rf /root/taskbot-move

  say "3/3 Осталось выключить старый"
  after_move
  echo "  Теперь на старом сервере: bash /tmp/move.sh old-finish $NEW $DOMAIN"
}

do_old_finish() {
  say "Выключаю ТАП-ТАП здесь — он уже работает на $NEW"
  docker compose down >/dev/null 2>&1 || true
  ok "контейнеры здесь остановлены; база и фото остались здесь копией на момент переноса"
  redirect_old
  rm -f "$BUNDLE"
  echo "    Файл $BUNDLE здесь удалён. С компьютера тоже удали: del taskbot-move.tgz"
}

do_old_resume() {
  say "Возвращаю бота на этот сервер"
  echo "    Если на новом боту дали запуститься — сначала останови его там: cd $DIR && docker compose stop"
  if running bot; then ok "бот здесь уже работает"; return 0; fi
  unredirect_old
  resume_here
}

do_old_images() {
  say "1/2 Свежий код и образы (бот работает)"
  build_here
  say "2/2 Файл с образами"
  local imgs=()
  mapfile -t imgs < <(images_here)
  docker save "${imgs[@]}" | gzip -1 > "$IMAGES"
  chmod 600 "$IMAGES"
  ok "$IMAGES — $(du -h "$IMAGES" | cut -f1): ${imgs[*]}"
  cat <<EOF

Дальше на компьютере (первая команда — с VPN, если без него этот сервер не открывается):
  scp root@$(my_ip):$IMAGES .
  scp taskbot-images.tgz root@$NEW:/root/
Потом на новом: bash /tmp/move.sh new-prepare $NEW
EOF
}

case "$MODE" in
  check) do_check ;;
  go) do_go ;;
  back) do_back ;;
  new-check) do_new_check ;;
  new-prepare) do_new_prepare ;;
  new-start) do_new_start ;;
  old-pack) do_old_pack ;;
  old-finish) do_old_finish ;;
  old-resume) do_old_resume ;;
  old-images) do_old_images ;;
esac
