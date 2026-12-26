#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ "$(uname)" == Linux && $EUID -ne 0 ]] || { echo "Запустите от обычного пользователя Linux."; exit 1; }
systemctl --user show-environment >/dev/null
[[ "$PWD" =~ ^/[a-zA-Z0-9_./-]+$ && -z "${VEXEL_HOME:-}" ]] || { echo "Для службы нужен простой путь и стандартная папка данных."; exit 1; }
unit=vexel.service
if systemctl --user is-active --quiet "$unit"; then
  echo "Сначала остановите службу командой systemctl --user stop $unit"
  exit 1
fi
VEXEL_BANNER_SHOWN=1 bash start.sh check
dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$dir"
cat > "$dir/$unit" <<EOF
[Unit]
Description=Playerok Vexel Telegram bot
After=network-online.target
[Service]
WorkingDirectory=$PWD/bot
ExecStart=$PWD/bot/.venv/bin/python -m vexel run
Restart=on-failure
RestartSec=30
NoNewPrivileges=true
UMask=0077
[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now "$unit"
echo "Управление  systemctl --user {status|restart|stop|start} $unit"
echo "Журнал      journalctl --user -u $unit -f"
