#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ ! -f bot/bootstrap.py ]]; then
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
case "${1:-}" in
  --banner) preview; exit 0 ;;
  --service) service=yes; set -- --build-only ;;
  --docker)
    preview
    export VEXEL_BANNER_SHOWN=1
    echo "[1/3] Docker Compose · сборка"
    docker compose build vexel
    echo "[2/3] Настройка и проверка доступа"
    docker compose run --rm -e VEXEL_BANNER_SHOWN=1 vexel check
    echo "[3/3] Запуск службы"
    exec docker compose up -d vexel ;;
  --build-only|"") ;;
  *) echo 'Usage: bash install.sh [--docker|--service|--build-only|--banner]' >&2; exit 2 ;;
esac

find_python() {
  local py
  for py in python3.13 python3.12 python3.11 python3.10 python3; do
    if "$py" -c 'import sys,venv,ensurepip; assert (3,10)<=sys.version_info[:2]<=(3,13)' 2>/dev/null; then
      PY="$py"
      return 0
    fi
  done
  return 1
}
case "$(uname -s)" in
  Linux)
    if ! find_python || ! command -v cc >/dev/null || ! command -v curl >/dev/null; then
      admin=()
      if (( EUID != 0 )); then admin=(sudo); fi
      "${admin[@]}" apt-get update
      "${admin[@]}" apt-get install -y python3 python3-venv build-essential curl ca-certificates
    fi ;;
  Darwin)
    xcode-select -p >/dev/null 2>&1 || { xcode-select --install; echo 'Restart after Command Line Tools finish installing.'; exit 1; }
    if ! find_python; then brew install python@3.12; fi ;;
  *) echo 'Use Setup.bat on Windows.'; exit 1 ;;
esac
find_python || { echo 'Install Python 3.10–3.13 with venv.'; exit 1; }
export PATH="$HOME/.cargo/bin:$PATH"
if ! command -v cargo >/dev/null; then
  curl --proto '=https' --tlsv1.2 -fsS https://sh.rustup.rs | sh -s -- -y --profile minimal
fi
"$PY" bot/bootstrap.py "$@"
if [[ "${service:-}" == yes ]]; then exec bash bot/service.sh; fi
