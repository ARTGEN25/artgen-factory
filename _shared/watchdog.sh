#!/usr/bin/env bash
# _shared/watchdog.sh — safety net for long worker sessions.
#
# usage: watchdog.sh [max_sec=20400] [run_id] [hook_cmd]
#
# Sleeps for max_sec (default 5h40m, capped by ttl_sec=20400), runs the optional
# hook, then force-closes the brain session as TIMEOUT_SAFE and drops
# /tmp/artgen_stop_requested so any cooperating loop knows to wind down.
#
# Step 2 bounded TTL: a pause / human takeover NEVER extends this lifetime and
# never stops the watchdog. If the control-plane session file declares ttl_sec
# (20400), the remaining lifetime is computed from its started_at, so a paused
# HUMAN_TAKEOVER session still fires TIMEOUT_SAFE at the same deadline.
#
# Designed to be launched as:  nohup bash _shared/watchdog.sh 20400 "$RUN_ID" &

set -uo pipefail

MAX_SEC="${1:-20400}"
RUN_ID="${2:-}"
HOOK_CMD="${3:-}"
TTL_CAP="${WATCHDOG_TTL_CAP:-20400}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "$MAX_SEC" in
  ''|*[!0-9]*) echo "WATCHDOG_ERROR: max_sec must be an integer" >&2; exit 2 ;;
esac
case "$TTL_CAP" in
  ''|*[!0-9]*) TTL_CAP=20400 ;;
esac
if [ "$MAX_SEC" -gt "$TTL_CAP" ]; then
  MAX_SEC="$TTL_CAP"
fi

# Honor the control-plane session ttl_sec (20400) and its original started_at
# so human takeover / resume cannot reset the bounded TTL.
SESSION_TTL_REMAIN="$(python3 - <<'PY' 2>/dev/null || true
import json, os, datetime, time
path = os.environ.get("CP_SESSION_FILE", "/tmp/cp_session.json")
try:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
except Exception:
    raise SystemExit(0)
if not isinstance(data, dict):
    raise SystemExit(0)
try:
    ttl = int(data.get("ttl_sec") or 20400)
except Exception:
    ttl = 20400
if ttl <= 0:
    ttl = 20400
started = str(data.get("started_at") or "").strip()
elapsed = 0
if started:
    try:
        norm = started.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        elapsed = max(0, int(time.time() - dt.timestamp()))
    except Exception:
        elapsed = 0
print(max(1, ttl - elapsed))
PY
)"
if [ -n "$SESSION_TTL_REMAIN" ]; then
  case "$SESSION_TTL_REMAIN" in
    ''|*[!0-9]*) ;;
    *)
      if [ "$SESSION_TTL_REMAIN" -lt "$MAX_SEC" ]; then
        MAX_SEC="$SESSION_TTL_REMAIN"
      fi
      ;;
  esac
fi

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
