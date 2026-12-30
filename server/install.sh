#!/bin/bash
# Установка бота YURT на чистый сервер Ubuntu. Запускать от root:
#   curl -fsSL https://raw.githubusercontent.com/ktoaziza-jpg/yurt-menu/main/server/install.sh -o install.sh && bash install.sh
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
RAW=https://raw.githubusercontent.com/ktoaziza-jpg/yurt-menu/${REF:-main}/server

apt-get -o DPkg::Lock::Timeout=300 update -q
apt-get -o DPkg::Lock::Timeout=300 install -yq python3-venv curl caddy
id yurt &>/dev/null || useradd --system --home /opt/yurt-bot --shell /usr/sbin/nologin yurt
mkdir -p /opt/yurt-bot /var/lib/yurt-bot
for f in bot.py reports.py; do curl -fsSL "$RAW/$f" -o "/opt/yurt-bot/$f"; done
[ -d /opt/yurt-bot/venv ] || python3 -m venv /opt/yurt-bot/venv
/opt/yurt-bot/venv/bin/pip install -q 'aiogram>=3.4,<4' openpyxl
chown -R yurt:yurt /var/lib/yurt-bot

if [ ! -f /etc/yurt-bot.env ]; then
  read -rsp "Вставьте НОВЫЙ токен бота и нажмите Enter (символы не видны): " T </dev/tty; echo
  T=$(printf '%s' "$T" | tr -cd 'A-Za-z0-9_:-')   # убираем невидимые символы от вставки
  (umask 077; printf 'BOT_TOKEN=%s\n' "$T" > /etc/yurt-bot.env)
fi

cat > /etc/systemd/system/yurt-bot.service <<'U'
[Unit]
Description=YURT Telegram bot
After=network-online.target
Wants=network-online.target
[Service]
User=yurt
WorkingDirectory=/var/lib/yurt-bot
EnvironmentFile=/etc/yurt-bot.env
Environment=DB_PATH=/var/lib/yurt-bot/yurt_orders.db
Environment=TZ=Asia/Riyadh
ExecStart=/opt/yurt-bot/venv/bin/python /opt/yurt-bot/bot.py
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
U
# HTTPS для кабинета с бонусами. Адрес должен совпадать с SERVER_URL в index.html
IP=$(curl -fsS4 https://api.ipify.org)
cat > /etc/caddy/Caddyfile <<C
${IP//./-}.nip.io {
	reverse_proxy /api/* 127.0.0.1:8080
}
C
systemctl enable caddy
systemctl restart caddy
systemctl daemon-reload
systemctl enable yurt-bot
systemctl restart yurt-bot
sleep 6
systemctl --no-pager status yurt-bot | head -5
journalctl -u yurt-bot -n 8 --no-pager
