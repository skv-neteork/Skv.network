#!/bin/bash
# Mandatory gate before skv_api is restarted. A non-zero exit must abort the restart.
# Host machines run runcore. A GitHub runner has no local sqlite, so it only runs the sync check.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${SKV_PYTHON:-/root/skv-core/runtime/mcp_venv/bin/python}"
if [ ! -x "$PY" ]; then
  PY=python3
fi
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
"$PY" "$ROOT/ops/check_mcp_public_sync.py"
if [ -x /root/gb35/runcore.sh ]; then
  LOG="${PREDEPLOY_LOG:-/root/gb35/predeploy_runcore.log}"
  /root/gb35/runcore.sh "$ROOT" "$LOG"
  "$PY" "$ROOT/ops/check_runcore_log.py" "$LOG"
elif [ "${GITHUB_ACTIONS:-}" = "true" ] || [ "${SKV_ALLOW_NO_RUNCORE:-}" = "1" ]; then
  echo "runcore.sh absent; public-tool sync only"
else
  echo "runcore.sh absent; set GITHUB_ACTIONS=true or SKV_ALLOW_NO_RUNCORE=1 to skip" >&2
  exit 1
fi
echo "predeploy check ok"
