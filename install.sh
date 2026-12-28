#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")"
if [[ "${1:-}" == --help || "${1:-}" == -h ]]; then
  echo 'bash install.sh [--doctor | --docker | --service | --build-only | --banner]'
  echo '--doctor проверяет локальные зависимости и systemd на Linux без установки и входа в аккаунт.'
  echo '--service устанавливает или обновляет пользовательскую службу Linux.'
  exit 0
fi
(( $# <= 1 )) || { echo "Проверьте параметры через bash install.sh --help." >&2; exit 2; }
if [[ ! -f bot/bootstrap.py ]]; then
  [[ "${1:-}" != --doctor ]] || { echo 'Запустите --doctor в каталоге проекта.' >&2; exit 1; }
  repo=${VEXEL_REPO:-}
  [[ "$repo" =~ ^https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\.git$ ]] || { echo 'Set VEXEL_REPO to the GitHub HTTPS clone URL.' >&2; exit 1; }
  dest="${VEXEL_DEST:-$HOME/vexel}"
  git clone --depth 1 -- "$repo" "$dest"
  cd "$dest"
  [[ -f bot/bootstrap.py ]] || exit 1
  exec bash install.sh "$@"
fi
preview() {
  if command -v python3 >/dev/null; then
    python3 bot/vexel/banner.py
  else
    if [[ -t 1 && "${TERM:-}" != dumb ]]; then
      printf '\033[2J\033[H'
    fi
    cat bot/vexel/banner.txt
  fi
}
service=no
export PATH="$HOME/.cargo/bin:$PATH"
case "${1:-}" in
  --banner) preview; exit 0 ;;
  --service) bash bot/service.sh --preflight; service=yes ;;
  --doctor) ;;
  --docker)
    preview
    export VEXEL_BANNER_SHOWN=1
    echo "[1/3] Docker Compose · сборка"
    docker compose build vexel plugin-runner
    echo "[2/3] Настройка и проверка доступа"
    docker compose run --rm -e VEXEL_BANNER_SHOWN=1 vexel check
    echo "[3/3] Запуск службы"
    exec docker compose up -d vexel ;;
  --build-only|"") ;;
  *) echo 'Проверьте параметры через bash install.sh --help.' >&2; exit 2 ;;
esac

find_python() {
  local py
  for py in python3.13 python3.12 python3.11 python3.10 python3; do
    if "$py" -B -c 'import sys,venv,ensurepip; sys.exit(not (3,10)<=sys.version_info[:2]<=(3,13))' 2>/dev/null; then
      PY="$py"
      return 0
    fi
  done
  return 1
}
check_rust() {
  local version
  version=$(rustc --version 2>/dev/null) || return 1
  [[ "$version" =~ ^rustc[[:space:]]+([0-9]+)\.([0-9]+) ]] || return 1
  (( BASH_REMATCH[1] > 1 || BASH_REMATCH[2] >= 89 )) && command -v cargo >/dev/null
}
if [[ "${1:-}" == --doctor ]]; then
  result=0
  if find_python; then "$PY" --version; else echo "Нужен Python 3.10–3.13 с venv и ensurepip."; result=1; fi
  if check_rust; then echo "Rust · $(rustc --version)"; else echo "Нужны Rust 1.89+ и Cargo."; result=1; fi
  for tool in cc curl; do
    if command -v "$tool" >/dev/null; then echo "$tool доступен."; else echo "Не найден $tool."; result=1; fi
  done
  free=$(df -Pk . | awk 'END {print $4}')
  echo "Свободно на диске · $(( free / 1024 )) МиБ"
  if (( free < 1048576 )); then echo "Мало места для сборки. Проверьте свободное место перед установкой."; fi
  state="${VEXEL_HOME:-$PWD/bot/state}"
  if [[ -f "$state/config.json" && -f "$state/session.cookies" ]]; then
    echo "Файлы настройки найдены. Доступ к аккаунту не проверялся."
  else
    echo "Требуется первичная настройка в интерактивном терминале."
  fi
  if [[ $(uname -s) == Linux ]]; then bash bot/service.sh --doctor || result=1; fi
  exit "$result"
fi
case "$(uname -s)" in
  Linux)
    if ! find_python || ! command -v cc >/dev/null || ! command -v curl >/dev/null; then
      command -v apt-get >/dev/null || { echo 'Установите Python 3.10–3.13 с venv, компилятор C, curl и ca-certificates.' >&2; exit 1; }
      admin=()
      if (( EUID != 0 )); then
        command -v sudo >/dev/null || { echo 'Для установки пакетов нужен sudo или помощь администратора.' >&2; exit 1; }
        admin=(sudo)
      fi
      "${admin[@]}" apt-get update
      "${admin[@]}" apt-get install -y python3 python3-venv build-essential curl ca-certificates
    fi ;;
  Darwin)
    xcode-select -p >/dev/null 2>&1 || { xcode-select --install; echo 'Restart after Command Line Tools finish installing.'; exit 1; }
    if ! find_python; then brew install python@3.12; fi ;;
  *) echo 'Use Setup.bat on Windows.'; exit 1 ;;
esac
find_python || { echo 'Install Python 3.10–3.13 with venv.'; exit 1; }
if ! command -v cargo >/dev/null; then
  curl --proto '=https' --tlsv1.2 -fsS https://sh.rustup.rs | sh -s -- -y --profile minimal
fi
check_rust || { echo "Нужны Rust 1.89+ и Cargo. При установке через rustup выполните rustup update stable." >&2; exit 1; }
if [[ "$service" == yes ]]; then exec bash bot/service.sh --install "$PY"; fi
"$PY" bot/bootstrap.py "$@"
