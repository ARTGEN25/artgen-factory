#!/usr/bin/env bash
# _shared/supervisor.sh — in-session self-heal for long-running workers.
#
# usage: supervisor.sh <dev|browser> [run_id]
#
# Why this exists
# ---------------
# A live session is three moving parts: the worker (dev_agent.py or
# x11vnc+websockify), a local port, and a Cloudflare quick tunnel. Any of them
# can die silently while the runner keeps billing. This loop notices within
# ~20s, restarts the dead part (max 5 consecutive retries per component),
# re-publishes SESSION_READY when the tunnel URL changed, and writes
# /tmp/artgen_diag.json so the next failure is explainable.
#
# Rules honoured here
# -------------------
# * Never prints a tunnel URL, PIN or token: every refreshed URL is
#   ::add-mask::'d the instant it is read.
# * Stops cleanly when /tmp/artgen_stop_requested exists.
# * Read-only towards Drive and the brain except for SESSION_READY posts.
#
# Env: APPS_SCRIPT_URL, APPS_SCRIPT_TOKEN, RUN_ID, TASK_ID, PROJECT_DIR,
#      PREVIEW_PORT, PROFILE_NAME (browser), SUPERVISOR_INTERVAL (default 20).

set -uo pipefail

MODE="${1:-}"
RUN_ID="${2:-${RUN_ID:-}}"
INTERVAL="${SUPERVISOR_INTERVAL:-20}"
MAX_RETRIES=5
DIAG="/tmp/artgen_diag.json"
STOP="/tmp/artgen_stop_requested"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "$MODE" in
  dev|browser) ;;
  *) echo "usage: supervisor.sh <dev|browser> [run_id]" >&2; exit 2 ;;
esac

HEALS=0
LAST_ERROR=""
STATUS="healthy"
STARTED_AT="$(date -u +%FT%TZ)"

declare -A RETRIES=()
declare -A COMP_STATE=()

note() { echo "SUPERVISOR: $*"; }

# --------------------------------------------------------------------------
# diagnostics
# --------------------------------------------------------------------------
diag_write() {
  MODE="$MODE" RUN_ID="$RUN_ID" STATUS="$STATUS" HEALS="$HEALS" \
  LAST_ERROR="$LAST_ERROR" STARTED_AT="$STARTED_AT" \
  DEV_AGENT="${COMP_STATE[dev_agent]:-unknown}" \
  X11VNC="${COMP_STATE[x11vnc]:-unknown}" \
  WEBSOCKIFY="${COMP_STATE[websockify]:-unknown}" \
  TUNNEL="${COMP_STATE[tunnel]:-unknown}" \
  python3 - "$DIAG" <<'PY'
import json, os, sys, time

path = sys.argv[1]
data = {
    "mode": os.environ.get("MODE", ""),
    "run_id": os.environ.get("RUN_ID", ""),
    "status": os.environ.get("STATUS", "unknown"),
    "heals": int(os.environ.get("HEALS", "0") or 0),
    "last_error": os.environ.get("LAST_ERROR", ""),
    "started_at": os.environ.get("STARTED_AT", ""),
    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "components": {
        "dev_agent": os.environ.get("DEV_AGENT", "unknown"),
        "x11vnc": os.environ.get("X11VNC", "unknown"),
        "websockify": os.environ.get("WEBSOCKIFY", "unknown"),
        "tunnel": os.environ.get("TUNNEL", "unknown"),
    },
}
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(data, fh, indent=2, sort_keys=True)
os.replace(tmp, path)
PY
}

mark_error() {
  LAST_ERROR="$1"
  note "ERROR: $1"
}

# --------------------------------------------------------------------------
# probes
# --------------------------------------------------------------------------
port_open() {
  (exec 3<>"/dev/tcp/127.0.0.1/${1}") 2>/dev/null
}

pid_alive() {
  local pidfile="$1"
  [ -f "$pidfile" ] || return 1
  local pid
  pid="$(cat "$pidfile" 2>/dev/null || true)"
  [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null
}

proc_alive() {
  pgrep -f "$1" >/dev/null 2>&1
}

tunnel_alive() {
  local name="$1" port="$2"
  pid_alive "/tmp/cf_${name}.pid" || return 1
  [ -s "/tmp/cf_${name}.url" ] || return 1
  port_open "$port"
}

# Registers ::add-mask:: on stdout (the runner parses it) and returns the value
# through MASKED_URL, so the URL itself is never captured into the log line.
mask_url_file() {
  local file="$1" url
  [ -s "$file" ] || return 1
  url="$(cat "$file" 2>/dev/null || true)"
  [ -n "$url" ] || return 1
  echo "::add-mask::$url"
  MASKED_URL="$url"
}

# --------------------------------------------------------------------------
# SESSION_READY republish (only when the tunnel URL actually changed)
# --------------------------------------------------------------------------
publish_session() {
  local json
  if [ "$MODE" = "dev" ]; then
    local tunnel preview pin
    mask_url_file /tmp/cf_dev.url || return 1
    tunnel="$MASKED_URL"
    mask_url_file /tmp/cf_preview.url || return 1
    preview="$MASKED_URL"
    pin="$(cat /tmp/bridge.token 2>/dev/null || true)"
    json="$(TUNNEL_URL="$tunnel" PREVIEW_URL="$preview" BRIDGE_PIN="$pin" \
            RUN_ID="$RUN_ID" TASK_ID="${TASK_ID:-}" \
            PROJECT_NAME="${PROJECT_NAME:-}" \
            python3 - <<'PY'
import json, os
print(json.dumps({
    "event_type": "SESSION_READY",
    "mode": "DEV_BRIDGE",
    "run_id": os.environ.get("RUN_ID", ""),
    "task_id": os.environ.get("TASK_ID", ""),
    "tunnel_url": os.environ.get("TUNNEL_URL", ""),
    "preview_url": os.environ.get("PREVIEW_URL", ""),
    "pin": os.environ.get("BRIDGE_PIN", ""),
    "project_name": os.environ.get("PROJECT_NAME", ""),
    "ttl_sec": 20400,
    "supervisor_refresh": True,
}))
PY
)"
  else
    local base novnc pin
    mask_url_file /tmp/cf_novnc.url || return 1
    base="$MASKED_URL"
    novnc="${base}/vnc.html?autoconnect=true&resize=scale"
    echo "::add-mask::$novnc"
    pin="$(cat /tmp/vnc.pin 2>/dev/null || true)"
    json="$(NOVNC_URL="$novnc" VNC_PIN="$pin" RUN_ID="$RUN_ID" \
            TASK_ID="${TASK_ID:-}" PROFILE_NAME="${PROFILE_NAME:-default}" \
            python3 - <<'PY'
import json, os
body = {
    "event_type": "SESSION_READY",
    "mode": "BROWSER_LIVE",
    "run_id": os.environ.get("RUN_ID", ""),
    "tunnel_url": os.environ.get("NOVNC_URL", ""),
    "pin": os.environ.get("VNC_PIN", ""),
    "ttl_sec": 20400,
    "profile_name": os.environ.get("PROFILE_NAME", "default"),
    "supervisor_refresh": True,
}
task_id = (os.environ.get("TASK_ID") or "").strip()
if task_id:
    body["task_id"] = task_id
print(json.dumps(body))
PY
)"
  fi

  [ -n "${json:-}" ] || return 1
  if bash "$SCRIPT_DIR/callback.sh" post "$json" >/dev/null 2>&1; then
    note "SESSION_READY republished"
    return 0
  fi
  mark_error "callback.sh post failed"
  return 1
}

# --------------------------------------------------------------------------
# component restarts
# --------------------------------------------------------------------------
bump() {
  local comp="$1"
  RETRIES[$comp]=$(( ${RETRIES[$comp]:-0} + 1 ))
  [ "${RETRIES[$comp]}" -le "$MAX_RETRIES" ]
}

reset_retry() { RETRIES["$1"]=0; }

restart_tunnel() {
  local name="$1" port="$2" comp="tunnel_${1}"
  bump "$comp" || { COMP_STATE[tunnel]="gave_up"; mark_error "tunnel ${name} exceeded retries"; return 1; }
  note "restarting tunnel ${name}"
  bash "$SCRIPT_DIR/tunnel_mgr.sh" stop "$name" >/dev/null 2>&1 || true
  if bash "$SCRIPT_DIR/tunnel_mgr.sh" start "$name" "$port" >/dev/null 2>&1; then
    HEALS=$((HEALS + 1))
    COMP_STATE[tunnel]="restarted"
    reset_retry "$comp"
    publish_session || true
    return 0
  fi
  COMP_STATE[tunnel]="restart_failed"
  mark_error "tunnel ${name} restart failed"
  return 1
}

restart_dev_agent() {
  bump "dev_agent" || { COMP_STATE[dev_agent]="gave_up"; mark_error "dev_agent exceeded retries"; return 1; }
  note "restarting dev_agent"
  local work="${PROJECT_DIR:-/tmp/work/app}"
  python3 "$SCRIPT_DIR/dev_agent.py" --work-dir "$work" --token-file /tmp/bridge.token \
    >/tmp/dev_agent.log 2>&1 &
  echo "$!" > /tmp/dev_agent.pid
  sleep 2
  if pid_alive /tmp/dev_agent.pid; then
    HEALS=$((HEALS + 1))
    COMP_STATE[dev_agent]="restarted"
    reset_retry "dev_agent"
    return 0
  fi
  COMP_STATE[dev_agent]="restart_failed"
  mark_error "dev_agent restart failed"
  return 1
}

restart_x11vnc() {
  bump "x11vnc" || { COMP_STATE[x11vnc]="gave_up"; mark_error "x11vnc exceeded retries"; return 1; }
  note "restarting x11vnc"
  x11vnc -display :99 -rfbauth /tmp/vnc.pass -rfbport 5900 \
    -localhost -forever -shared -noxdamage -nolookup -nopw \
    >>/tmp/x11vnc.log 2>&1 &
  sleep 2
  if port_open 5900; then
    HEALS=$((HEALS + 1))
    COMP_STATE[x11vnc]="restarted"
    reset_retry "x11vnc"
    return 0
  fi
  COMP_STATE[x11vnc]="restart_failed"
  mark_error "x11vnc restart failed"
  return 1
}

restart_websockify() {
  bump "websockify" || { COMP_STATE[websockify]="gave_up"; mark_error "websockify exceeded retries"; return 1; }
  note "restarting websockify"
  websockify --web=/usr/share/novnc "127.0.0.1:6080" "127.0.0.1:5900" \
    >>/tmp/websockify.log 2>&1 &
  sleep 2
  if port_open 6080; then
    HEALS=$((HEALS + 1))
    COMP_STATE[websockify]="restarted"
    reset_retry "websockify"
    return 0
  fi
  COMP_STATE[websockify]="restart_failed"
  mark_error "websockify restart failed"
  return 1
}

# --------------------------------------------------------------------------
# one supervision pass
# --------------------------------------------------------------------------
check_dev() {
  local port="${PREVIEW_PORT:-3000}"
  COMP_STATE[dev_agent]="ok"
  COMP_STATE[tunnel]="ok"

  if ! pid_alive /tmp/dev_agent.pid || ! port_open 2222; then
    restart_dev_agent || true
  fi

  if ! tunnel_alive dev 2222; then
    restart_tunnel dev 2222 || true
  fi

  # The preview tunnel is only useful once something listens on the port. Until
  # then leave it alone: restarting it every pass would mint a new URL and spam
  # SESSION_READY while the user is still writing their server.
  if ! port_open "$port"; then
    COMP_STATE[preview]="waiting"
  else
    COMP_STATE[preview]="ok"
    if ! tunnel_alive preview "$port"; then
      restart_tunnel preview "$port" || true
    fi
  fi
}

check_browser() {
  COMP_STATE[x11vnc]="ok"
  COMP_STATE[websockify]="ok"
  COMP_STATE[tunnel]="ok"

  if ! proc_alive "x11vnc -display :99" || ! port_open 5900; then
    restart_x11vnc || true
  fi
  if ! proc_alive "websockify" || ! port_open 6080; then
    restart_websockify || true
  fi
  if ! tunnel_alive novnc 6080; then
    restart_tunnel novnc 6080 || true
  fi
}

# --------------------------------------------------------------------------
# main loop
# --------------------------------------------------------------------------
note "start mode=${MODE} interval=${INTERVAL}s run=${RUN_ID:-unknown}"
diag_write

while [ ! -f "$STOP" ]; do
  if [ "$MODE" = "dev" ]; then check_dev; else check_browser; fi

  if [ -n "$LAST_ERROR" ]; then
    STATUS="degraded"
  else
    STATUS="healthy"
  fi
  diag_write

  # Sleep in 1s slices so a stop request is honoured promptly.
  local_slept=0
  while [ "$local_slept" -lt "$INTERVAL" ]; do
    [ -f "$STOP" ] && break
    sleep 1
    local_slept=$((local_slept + 1))
  done
done

STATUS="stopped"
diag_write
note "stop requested after ${HEALS} heal(s)"
exit 0
