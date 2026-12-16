#!/usr/bin/env bash
# _shared/tunnel_mgr.sh — named Cloudflare quick tunnels with silent URLs.
#
# usage: tunnel_mgr.sh start <name> <port>
#        tunnel_mgr.sh stop  <name>
#
# State lives in /tmp:
#   /tmp/cf_<name>.log   raw cloudflared output (contains the URL — never cat it)
#   /tmp/cf_<name>.url   public URL, mode 600
#   /tmp/cf_<name>.pid   process id
#   /tmp/tunnel_fail_cause  last failure class: TUNNEL_429 | TUNNEL_TIMEOUT | TUNNEL_FAIL
#
# The URL is registered with ::add-mask:: the instant it is found and is never
# written to stdout.

set -uo pipefail

BIN_DIR="/tmp/bin"
BIN="${BIN_DIR}/cloudflared"
CF_URL_RE='https://[a-zA-Z0-9.-]+\.trycloudflare\.com'
# Quick tunnels are rate limited per egress IP; 300s lets a 429 window cool down
# without letting a preview job hang forever.
TUNNEL_DEADLINE_SEC="${TUNNEL_DEADLINE_SEC:-300}"

ACTION="${1:-}"
NAME="${2:-}"
PORT="${3:-}"

usage() {
  echo "usage: tunnel_mgr.sh {start|stop} <name> [port]" >&2
  exit 2
}

[ -n "$ACTION" ] || usage
[ -n "$NAME" ] || usage

LOG="/tmp/cf_${NAME}.log"
URL_FILE="/tmp/cf_${NAME}.url"
PID_FILE="/tmp/cf_${NAME}.pid"

log_paths() {
  LOG="/tmp/cf_${NAME}.log"
  URL_FILE="/tmp/cf_${NAME}.url"
  PID_FILE="/tmp/cf_${NAME}.pid"
}

ensure_bin() {
  [ -x "$BIN" ] && "$BIN" --version >/dev/null 2>&1 && return 0
  mkdir -p "$BIN_DIR" || return 1
  local tmp="${BIN}.part.$$"
  # GitHub's `latest/download` can answer with an HTML error page that curl
  # happily saves; that produced an executable-looking file that died in
  # milliseconds and left every preview without a URL. Prove the binary runs
  # before trusting it.
  curl -fsSL --max-time 180 -o "$tmp" \
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64" \
    2>/dev/null || { rm -f "$tmp"; return 1; }
  chmod +x "$tmp" || { rm -f "$tmp"; return 1; }
  if ! "$tmp" --version >/dev/null 2>&1; then
    rm -f "$tmp"
    return 1
  fi
  mv "$tmp" "$BIN" || { rm -f "$tmp"; return 1; }
}

# Print the tail of the tunnel log with any URL masked. A failed attempt has no
# URL yet, so this is the only way to see WHY cloudflared refused to start.
diag_tail() {
  [ -f "$LOG" ] || return 0
  echo "TUNNEL_DIAG (masked):" >&2
  sed -E 's#https://[^ ]*\.trycloudflare\.com#<url>#g' "$LOG" 2>/dev/null \
    | tail -n 12 | sed 's/^/  /' >&2
}

kill_saved() {
  [ -f "$PID_FILE" ] || return 0
  local pid
  pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null; then
    pkill -TERM -P "$pid" 2>/dev/null || true
    kill -TERM "$pid" 2>/dev/null || true
    local i
    for i in 1 2 3 4 5 6 7 8 9 10; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.2
    done
    kill -KILL "$pid" 2>/dev/null || true
  fi
  return 0
}

start_tunnel() {
  [ -n "$PORT" ] || usage
  log_paths
  rm -f /tmp/tunnel_fail_cause
  ensure_bin || {
    echo "TUNNEL_ERROR: cloudflared download failed" >&2
    printf '%s\n' TUNNEL_FAIL > /tmp/tunnel_fail_cause
    exit 1
  }

  local url="" pid="" attempt i ok=0

  # Quick-tunnel provisioning is rate limited (HTTP 429) on shared egress IPs:
  # the smoke run failed 4/4 with "429 Tunnelstore request failed" because the
  # old loop hammered the same endpoint every 10s, which keeps the limit warm.
  # Back off hard on 429 (30/60/90/120s), fall back to HTTP/2 + IPv4 after the
  # first failure, and stop at a deadline instead of an attempt count.
  local deadline=$(( $(date +%s) + TUNNEL_DEADLINE_SEC ))
  local attempt=0 failed_sleep=0
  # Why the last attempt failed, in the vocabulary the workflow reports:
  # TUNNEL_429 (rate limited), TUNNEL_TIMEOUT (deadline), TUNNEL_FAIL (other).
  local last_cause="TUNNEL_FAIL" hit_deadline=0
  while :; do
    attempt=$((attempt + 1))
    kill_saved
    rm -f "$URL_FILE"

    local proto_args=()
    if [ "$attempt" -ge 2 ]; then
      proto_args=(--protocol http2 --edge-ip-version 4)
    fi

    : > "$LOG"
    nohup "$BIN" tunnel --no-autoupdate "${proto_args[@]}" \
      --url "http://127.0.0.1:${PORT}" >>"$LOG" 2>&1 &
    pid=$!
    echo "$pid" > "$PID_FILE"

    url=""
    for i in $(seq 1 60); do
      url="$(grep -oE "$CF_URL_RE" "$LOG" 2>/dev/null | head -n 1 || true)"
      [ -n "$url" ] && break
      if ! kill -0 "$pid" 2>/dev/null; then
        break
      fi
      sleep 0.5
    done

    if [ -n "$url" ]; then
      ok=1
      break
    fi

    echo "TUNNEL_RETRY: ${NAME} attempt ${attempt} failed" >&2
    diag_tail
    kill_saved

    if grep -qE '429|[Tt]unnelstore request failed|rate.?limit' "$LOG" 2>/dev/null; then
      failed_sleep=1
      last_cause="TUNNEL_429"
      echo "TUNNEL_RATE_LIMITED: ${NAME} attempt ${attempt} (backing off)" >&2
    else
      last_cause="TUNNEL_FAIL"
    fi

    if [ "$failed_sleep" = "1" ]; then
      case "$attempt" in
        1) pause=30 ;;
        2) pause=60 ;;
        3) pause=90 ;;
        *) pause=120 ;;
      esac
    else
      pause=10
    fi
    if [ $(( $(date +%s) + pause )) -ge "$deadline" ]; then
      echo "TUNNEL_ERROR: ${NAME} deadline reached after ${attempt} attempt(s)" >&2
      hit_deadline=1
      break
    fi
    sleep "$pause"
  done

  if [ "$ok" -ne 1 ] || [ -z "$url" ]; then
    echo "TUNNEL_ERROR: no URL after ${attempt:-0} attempts" >&2
    # One machine-readable line for the workflow's failure card. A 429 is the
    # caller's problem to retry later; anything else usually means the binary
    # or the network, which a retry will not fix.
    local cause="$last_cause"
    if [ "$hit_deadline" = "1" ] && [ "$cause" != "TUNNEL_429" ]; then
      cause="TUNNEL_TIMEOUT"
    fi
    printf '%s\n' "$cause" > /tmp/tunnel_fail_cause
    echo "TUNNEL_FAIL_CAUSE: ${cause}" >&2
    exit 1
  fi

  # Register the secret BEFORE anything else can touch it.
  echo "::add-mask::${url}"
  ( umask 077; printf '%s\n' "$url" > "$URL_FILE" )
  chmod 600 "$URL_FILE" 2>/dev/null || true

  rm -f /tmp/tunnel_fail_cause
  echo "TUNNEL_STARTED: ${NAME}"
}

stop_tunnel() {
  log_paths
  kill_saved
  rm -f "$LOG" "$URL_FILE" "$PID_FILE"
  echo "TUNNEL_STOPPED: ${NAME}"
}

case "$ACTION" in
  start) start_tunnel ;;
  stop)  stop_tunnel ;;
  *)     usage ;;
esac
