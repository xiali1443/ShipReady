#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname -- "$0")"
if [[ ! -x .venv/bin/python ]]; then
  "${PYTHON:-python3}" -m venv .venv
fi
py=.venv/bin/python
"$py" -m pip install --disable-pip-version-check -r requirements.lock
if [[ -z "${SHIPREADY_CHROMIUM_EXECUTABLE:-}" ]]; then
  "$py" -m playwright install chromium
fi
npm --prefix frontend ci --no-audit
npm --prefix frontend run build
url=http://127.0.0.1:7860
printf '\nShipReady: %s\nPress Ctrl+C to stop.\n' "$url"
env_args=()
if [[ -f .env ]]; then env_args=(--env-file .env); fi
exec "$py" -m uvicorn shipready.api:app --host 127.0.0.1 --port 7860 "${env_args[@]}"
