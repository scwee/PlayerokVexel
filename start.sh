#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")/bot"
if [[ ! -x .venv/bin/python || ! -x "${VEXEL_BIN:-.runtime/vexel-bridge}" ]]; then
  echo "Сборка не завершена. В корне проекта выполните bash install.sh --build-only." >&2
  exit 1
fi
exec .venv/bin/python -m vexel "$@"
