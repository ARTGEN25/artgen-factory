#!/usr/bin/env bash
# _shared/watchdog.sh — safety net for long worker sessions.
#
# usage: watchdog.sh [max_sec=20400] [run_id] [hook_cmd]
#
# Sleeps for max_sec (default 5h40m), runs the optional hook, then force-closes
# the brain session as TIMEOUT_SAFE and drops /tmp/artgen_stop_requested so any
# cooperating loop knows to wind down.
#
# Designed to be launched as:  nohup bash _shared/watchdog.sh 20400 "$RUN_ID" &

set -uo pipefail

MAX_SEC="${1:-20400}"
RUN_ID="${2:-}"
HOOK_CMD="${3:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "$MAX_SEC" in
  ''|*[!0-9]*) echo "WATCHDOG_ERROR: max_sec must be an integer" >&2; exit 2 ;;
esac

sleep "$MAX_SEC"

if [ -n "$HOOK_CMD" ]; then
  bash -c "$HOOK_CMD" || true
fi

PAYLOAD="$(RUN_ID="$RUN_ID" python3 - <<'PY'
import json, os
print(json.dumps({
    "event_type": "SESSION_CLOSED",
    "run_id": os.environ.get("RUN_ID", ""),
    "force": True,
    "status": "TIMEOUT_SAFE",
    "summary": "watchdog timeout",
}))
PY
)"

bash "${SCRIPT_DIR}/callback.sh" post "$PAYLOAD" || true

touch /tmp/artgen_stop_requested
echo "WATCHDOG_FIRED: TIMEOUT_SAFE"
