#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")/bot"
exec .venv/bin/python -m vexel "$@"
