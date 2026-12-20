#!/usr/bin/env bash
# _shared/supervisor.sh — in-session self-heal for long-running workers.
#
# usage: supervisor.sh <dev|browser> [run_id]
#
# Why this exists
# ---------------
# A live session is three moving parts: the worker (dev_agent.py or
# Chrome + chrome_ui.py), a local port, and a Cloudflare quick tunnel. Any of
# them can die silently while the runner keeps billing. This loop notices within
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
START_URL="${BROWSER_START_URL:-https://www.google.com/}"

case "$MODE" in
  dev|browser) ;;
  *) echo "usage: supervisor.sh <dev|browser> [run_id]" >&2; exit 2 ;;
esac

HEALS=0
LAST_ERROR=""
LAST_ANNOUNCED=""
STATUS="healthy"
STARTED_AT="$(date -u +%FT%TZ)"

# The workflow already announced the initial session; only re-announce when the
# tunnel URL actually changes under us.
if [ "$MODE" = "browser" ]; then
  LAST_ANNOUNCED="$(cat /tmp/cf_stream.url 2>/dev/null || true)"
fi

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
  CHROME_UI="${COMP_STATE[chrome_ui]:-unknown}" \
  CHROME="${COMP_STATE[chrome]:-unknown}" \
  STREAM="${COMP_STATE[stream]:-unknown}" \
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
        "chrome_ui": os.environ.get("CHROME_UI", "unknown"),
        "chrome": os.environ.get("CHROME", "unknown"),
        "stream": os.environ.get("STREAM", "unknown"),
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
    local base host ui_url ws_url token
    mask_url_file /tmp/cf_stream.url || return 1
    base="$MASKED_URL"
    host="${base#https://}"
    token="$(cat /tmp/stream.token 2>/dev/null || true)"
    [ -n "$token" ] || return 1
    echo "::add-mask::${token}"
    ui_url="${base}/?t=${token}"
    ws_url="wss://${host}/ws?t=${token}"
    echo "::add-mask::${ui_url}"
    echo "::add-mask::${ws_url}"
    local session_mode="${SESSION_MODE:-autonomous}" allowed_domains="${ALLOWED_DOMAINS:-}"
    json="$(UI_URL="$ui_url" WS_URL="$ws_url" STREAM_TOKEN="$token" RUN_ID="$RUN_ID" \
            TASK_ID="${TASK_ID:-}" PROFILE_NAME="${PROFILE_NAME:-default}" \
            SESSION_MODE="$session_mode" ALLOWED_DOMAINS="$allowed_domains" \
            python3 - <<'PY'
import json, os

mode = str(os.environ.get("SESSION_MODE") or "autonomous").strip().lower()
if mode == "copilot":
    mode = "co-pilot"
if mode not in ("autonomous", "co-pilot", "manual"):
    mode = "autonomous"
allowed = [d.strip().lower()[:253] for d in
           str(os.environ.get("ALLOWED_DOMAINS") or "").split(",") if d.strip()]
paused = False
try:
    with open("/tmp/cp_session.json", encoding="utf-8") as fh:
        sess = json.load(fh)
    if isinstance(sess, dict):
        raw_mode = str(sess.get("session_mode") or "").strip().lower()
        if raw_mode == "copilot":
            raw_mode = "co-pilot"
        if raw_mode in ("autonomous", "co-pilot", "manual"):
            mode = raw_mode
        if isinstance(sess.get("allowed_domains"), list):
            allowed = [str(d).strip().lower()[:253] for d in sess["allowed_domains"]
                       if str(d).strip()][:50]
        paused = bool(sess.get("paused"))
except Exception:
    pass
body = {
    "event_type": "SESSION_READY",
    "mode": "BROWSER_LIVE",
    "run_id": os.environ.get("RUN_ID", ""),
    "tunnel_url": os.environ.get("UI_URL", ""),
    "ws_url": os.environ.get("WS_URL", ""),
    "pin": os.environ.get("STREAM_TOKEN", ""),
    "ttl_sec": 20400,
    "ui": "chrome-cdp",
    "profile_name": os.environ.get("PROFILE_NAME", "default"),
    "session_mode": mode,
    "allowed_domains": allowed,
    "paused": paused,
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
    LAST_ANNOUNCED="$(cat /tmp/cf_stream.url 2>/dev/null || true)"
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

stream_health() {
  curl -fsS --max-time 4 "http://127.0.0.1:6080/health" >/dev/null 2>&1
}

find_chrome() {
  local candidate
  for candidate in google-chrome google-chrome-stable chromium chromium-browser; do
    if command -v "$candidate" >/dev/null 2>&1; then
      command -v "$candidate"
      return 0
    fi
  done
  return 1
}

restart_chrome_ui() {
  bump "chrome_ui" || { COMP_STATE[chrome_ui]="gave_up"; mark_error "chrome_ui exceeded retries"; return 1; }
  note "restarting chrome_ui"
  pkill -f "chrome_ui.py" >/dev/null 2>&1 || true
  sleep 0.5
  python3 "$SCRIPT_DIR/chrome_ui.py" >>/tmp/chrome_ui.log 2>&1 &
  echo "$!" > /tmp/chrome_ui.pid
  local ok=0
  for _ in $(seq 1 20); do
    if stream_health; then ok=1; break; fi
    sleep 1
  done
  if [ "$ok" -eq 1 ]; then
    HEALS=$((HEALS + 1))
    COMP_STATE[chrome_ui]="restarted"
    reset_retry "chrome_ui"
    return 0
  fi
  COMP_STATE[chrome_ui]="restart_failed"
  mark_error "chrome_ui restart failed"
  return 1
}

restart_chrome() {
  bump "chrome" || { COMP_STATE[chrome]="gave_up"; mark_error "chrome exceeded retries"; return 1; }
  note "restarting chrome"
  local bin
  bin="$(find_chrome)" || { COMP_STATE[chrome]="no_binary"; mark_error "chrome binary missing"; return 1; }
  pkill -f "remote-debugging-port=9222" >/dev/null 2>&1 || true
  sleep 1
  DISPLAY=:99 "$bin" \
    --user-data-dir=/tmp/chrome-profile \
    --remote-debugging-port=9222 \
    --remote-debugging-address=127.0.0.1 \
    --no-sandbox --disable-dev-shm-usage --disable-gpu \
    --no-first-run --no-default-browser-check \
    --password-store=basic \
    --window-size=1280,800 --window-position=0,0 \
    "$START_URL" >>/tmp/chrome.log 2>&1 &
  local ok=0
  for _ in $(seq 1 40); do
    if curl -fsS --max-time 2 "http://127.0.0.1:9222/json/version" >/dev/null 2>&1; then ok=1; break; fi
    sleep 1
  done
  if [ "$ok" -eq 1 ]; then
    HEALS=$((HEALS + 1))
    COMP_STATE[chrome]="restarted"
    reset_retry "chrome"
    return 0
  fi
  COMP_STATE[chrome]="restart_failed"
  mark_error "chrome restart failed"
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
  COMP_STATE[chrome_ui]="ok"
  COMP_STATE[chrome]="ok"
  COMP_STATE[stream]="ok"
  COMP_STATE[tunnel]="ok"

  # Chrome must answer CDP on 9222; anything else means the tab is gone.
  if ! curl -fsS --max-time 3 "http://127.0.0.1:9222/json/version" >/dev/null 2>&1; then
    COMP_STATE[chrome]="down"
    restart_chrome || true
  fi

  # The stream server is the only public door: pid + real HTTP /health.
  if ! proc_alive "chrome_ui.py" || ! stream_health; then
    COMP_STATE[chrome_ui]="down"
    restart_chrome_ui || true
  fi

  if ! tunnel_alive stream 6080; then
    COMP_STATE[tunnel]="down"
    restart_tunnel stream 6080 || true
  elif [ "$(cat /tmp/cf_stream.url 2>/dev/null || true)" != "$LAST_ANNOUNCED" ]; then
    # Tunnel URL changed (fresh start or a heal): re-announce it exactly once.
    if publish_session; then
      LAST_ANNOUNCED="$(cat /tmp/cf_stream.url 2>/dev/null || true)"
    fi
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
