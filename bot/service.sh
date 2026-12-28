#!/usr/bin/env bash
# Install only a user unit owned by this exact checkout.
set -euo pipefail
umask 077
cd -P "$(dirname "$0")/.."
unit=vexel.service
dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
target="$dir/$unit"
state="${VEXEL_HOME:-$PWD/bot/state}"
runtime="$PWD/bot/.runtime"
bridge="$runtime/vexel-bridge"
mode=${1:---use-built}

fail() { echo "$*" >&2; exit 1; }
ctl() { systemctl --user "$@"; }

render_unit() {
  cat <<EOF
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
EOF
  if [[ "${1:-}" != legacy ]]; then
    cat <<EOF
Environment=VEXEL_HOME=$state
Environment=PYTHONUNBUFFERED=1
Environment=VEXEL_SERVICE=1
RestartPreventExitStatus=78
TimeoutStopSec=150
EOF
  fi
  printf '%s\n' '[Install]' 'WantedBy=default.target'
}

check_unit() {
  local fragment
  fragment=$(ctl show "$unit" --property=FragmentPath --value 2>/dev/null) || [[ $? == 4 ]] || fail "Не удалось проверить существующую службу $unit."
  [[ -z "$fragment" || "$fragment" == "$target" ]] || fail "Уже есть $unit в другом каталоге. Служба оставлена без изменений."
  [[ ! -L "$target" ]] || fail "Вместо файла $unit найдена ссылка. Проверьте конфигурацию systemd."
  if [[ -e "$target" ]]; then
    [[ -f "$target" ]] || fail "Проверьте путь к $unit."
    if ! render_unit | cmp -s - "$target"; then
      if [[ "$state" != "$PWD/bot/state" ]] || ! render_unit legacy | cmp -s - "$target"; then
        fail "Существующий $unit отличается. Проверьте каталог проекта и VEXEL_HOME. Пользовательские настройки вносите через systemctl --user edit vexel."
      fi
    fi
  fi
}

[[ $(uname -s) == Linux && $(id -u) != 0 ]] || fail "Для --service войдите по SSH как обычный пользователь Linux без sudo."
[[ "$PWD" =~ ^/[a-zA-Z0-9_./-]+$ && "$state" =~ ^/[a-zA-Z0-9_./-]+$ ]] || fail "Для службы нужны абсолютные пути проекта и VEXEL_HOME без пробелов и спецсимволов."
[[ "$dir" == /* && -z "${VEXEL_BIN:-}" ]] || fail "Проверьте XDG_CONFIG_HOME и уберите переопределение VEXEL_BIN."
command -v systemctl >/dev/null || fail "Нужен пользовательский systemd. Также доступна установка --docker."
command -v flock >/dev/null || fail "Нужна команда flock из util-linux."
ctl show-environment >/dev/null 2>&1 || fail "Нет доступа к systemd --user. Войдите по SSH под владельцем бота и выполните systemctl --user status."
check_unit
if [[ "$mode" == --doctor || "$mode" == --preflight ]]; then
  echo "systemd --user доступен."
  if [[ $(loginctl show-user "$(id -un)" --property=Linger --value 2>/dev/null || true) != yes ]]; then
    echo 'Для работы после выхода из SSH и запуска при загрузке настройте linger через sudo loginctl enable-linger "$(id -un)".'
  else
    echo "linger включён."
  fi
  [[ "$mode" != --doctor ]] || exit 0
fi
if [[ ! -f "$state/config.json" && ! -t 0 ]]; then
  fail "Для первой настройки откройте интерактивный SSH-терминал и повторите bash install.sh --service. При готовой сборке используйте bash start.sh setup."
fi
if [[ -f "$state/config.json" && ! -f "$state/session.cookies" ]]; then
  fail "Не найден файл сессии. Проверьте VEXEL_HOME или выполните bash start.sh setup."
fi
[[ "$mode" != --preflight ]] || exit 0
[[ "$mode" == --install || "$mode" == --use-built ]] || fail "Запустите bash install.sh --service."
mkdir -p "$dir" "$runtime"
exec 9>"$dir/.vexel-install.lock"
flock -n 9 || fail "Другая установка Vexel уже выполняется."
check_unit
export VEXEL_HOME="$state"
stage=$(mktemp -d "$runtime/.install.XXXXXXXX")
temp_unit=""
old_unit=""
active=no
enabled=no
stopped=no
swapped=no
changed=no

finish() {
  local result=$?
  trap - EXIT INT TERM
  set +e
  if (( result != 0 )); then
    if [[ "$changed" == yes ]]; then
      ctl stop "$unit" >/dev/null 2>&1
      if [[ "$enabled" == no ]]; then ctl disable "$unit" >/dev/null 2>&1; fi
      if [[ -n "$old_unit" ]]; then
        mv -f "$old_unit" "$target" || echo "Не удалось восстановить службу. Копия в $old_unit" >&2
        old_unit=""
      else
        rm -f "$target"
      fi
      ctl daemon-reload
    fi
    if [[ "$swapped" == yes ]]; then
      if [[ -f "$stage/previous" ]]; then
        mv -f "$stage/previous" "$bridge" || echo "Предыдущая сборка осталась в $stage/previous" >&2
      else
        rm -f "$bridge"
      fi
    fi
    if [[ "$stopped" == yes ]]; then
      echo "Обновление не завершено. Возвращаю прежнюю службу." >&2
      ctl start "$unit" || echo "Не удалось запустить службу. Проверьте journalctl --user -u vexel." >&2
    fi
  else
    rm -f "$stage/previous"
  fi
  [[ -z "$temp_unit" ]] || rm -f "$temp_unit"
  [[ -z "$old_unit" ]] || rm -f "$old_unit"
  rm -f "$stage/vexel-bridge"
  rmdir "$stage" 2>/dev/null
  exit "$result"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
if [[ "$mode" == --install ]]; then
  "$2" bot/bootstrap.py --build-only --stage "$stage"
  [[ -f "$stage/vexel-bridge" ]] || fail "Сборка не создала исполняемый файл."
else
  [[ -x "$bridge" ]] || fail "Сначала выполните bash install.sh --build-only."
fi

check_unit
temp_unit=$(mktemp "$dir/.vexel-unit.XXXXXXXX")
render_unit >"$temp_unit"
if [[ -f "$target" ]]; then
  old_unit=$(mktemp "$dir/.vexel-backup.XXXXXXXX")
  cp -p "$target" "$old_unit"
fi
if ctl is-active --quiet "$unit"; then active=yes; fi
if ctl is-enabled --quiet "$unit"; then enabled=yes; fi
if [[ "$active" == yes ]]; then
  [[ -n "$old_unit" && -f "$state/config.json" ]] || fail "Служба запущена из другого каталога. Проверьте systemctl --user status vexel."
  ctl stop "$unit"
  stopped=yes
fi
if [[ "$mode" == --install ]]; then
  VEXEL_BIN="$stage/vexel-bridge" VEXEL_BANNER_SHOWN=1 bash start.sh check
  if [[ -f "$bridge" ]]; then cp -p "$bridge" "$stage/previous"; fi
  mv -f "$stage/vexel-bridge" "$bridge"
  swapped=yes
else
  VEXEL_BANNER_SHOWN=1 bash start.sh check
fi
mv -f "$temp_unit" "$target"
changed=yes
ctl daemon-reload
if [[ "$enabled" == no ]]; then ctl enable "$unit"; fi
ctl start "$unit"
ctl is-active --quiet "$unit" || fail "Служба не запустилась. Проверьте journalctl --user -u vexel."
echo "Управление  systemctl --user {status|restart|stop|start} $unit"
echo "Журнал      journalctl --user -u $unit -f"
