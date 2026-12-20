#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
launcher_python=${SHIPREADY_PYTHON:-${PYTHON:-}}
if [[ -z "$launcher_python" ]]; then
  if command -v python3.12 >/dev/null 2>&1; then
    launcher_python=python3.12
  elif command -v python3 >/dev/null 2>&1; then
    launcher_python=python3
  else
    echo "[shipready] Python 3.12 is required; install it or set SHIPREADY_PYTHON." >&2
    exit 1
  fi
fi
exec "$launcher_python" -m scripts.launch "$@"
