#!/usr/bin/with-contenv bashio
# with-contenv imports the container environment (incl. SUPERVISOR_TOKEN) that
# s6-overlay otherwise hides from the CMD process. Then hand off to the service.
set -euo pipefail

if [ -z "${SUPERVISOR_TOKEN:-}" ] && [ -z "${HASSIO_TOKEN:-}" ]; then
  echo "[config_apply] FATAL: no SUPERVISOR_TOKEN (hassio_api: true required)" >&2
  exit 1
fi

exec python3 -u /run.py