#!/usr/bin/env bash
# _shared/browser_boot.sh — visible Chrome + CDP screencast stream on a runner.
#
# Brings up, in order: packages, profile restore, Xvfb :99, Chrome with CDP on
# 127.0.0.1:9222, and the decoupled stream server (_shared/chrome_ui.py) on
# 127.0.0.1:6080. No x11vnc, no noVNC, no websockify: the UI is plain HTML/JS
# fed by JPEG frames straight off Chrome's DevTools screencast.
#
# The stream token is generated here, masked immediately and written to
# /tmp/stream.token (0600). It is never echoed.
#
# Env: PROFILE_NAME (default "default"), APPS_SCRIPT_URL, APPS_SCRIPT_TOKEN.

set -uo pipefail

PROFILE="${PROFILE_NAME:-default}"
DISPLAY_NUM=":99"
CDP_PORT=9222
STREAM_PORT=6080
STREAM_TOKEN_FILE=/tmp/stream.token
# First page the human sees when the one-tap UI opens. Override with
# BROWSER_START_URL if a task needs a different starting point.
START_URL="${BROWSER_START_URL:-https://www.google.com/}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

say() { echo "$*"; }

# --------------------------------------------------------------------------
# 1. packages
# --------------------------------------------------------------------------
say "BOOT_STAGE: packages"
need_pkgs=()
command -v Xvfb >/dev/null 2>&1 || need_pkgs+=(xvfb)
command -v xdpyinfo >/dev/null 2>&1 || need_pkgs+=(x11-utils)

if [ "${#need_pkgs[@]}" -gt 0 ]; then
  say "PKGS_INSTALL: ${need_pkgs[*]}"
  # Runner apt mirrors occasionally stall; every call is bounded so a bad
  # mirror costs minutes, not the whole session.
  sudo env DEBIAN_FRONTEND=noninteractive timeout 240 apt-get \
    -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 \
    -o Acquire::Retries=0 -o Acquire::ForceIPv4=true update -qq >/dev/null 2>&1 \
    || say "PKGS_UPDATE_SKIPPED"
  sudo env DEBIAN_FRONTEND=noninteractive timeout 420 apt-get \
    -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 \
    -o Acquire::Retries=0 -o Acquire::ForceIPv4=true install -y -qq "${need_pkgs[@]}" \
    >/dev/null 2>&1 || say "PKGS_INSTALL_PARTIAL"
fi

CHROME=""
for candidate in google-chrome google-chrome-stable chromium chromium-browser; do
  if command -v "$candidate" >/dev/null 2>&1; then
    CHROME="$(command -v "$candidate")"
    break
  fi
done
if [ -z "$CHROME" ]; then
  say "PKGS_INSTALL: chromium"
  sudo env DEBIAN_FRONTEND=noninteractive timeout 420 apt-get \
    -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 \
    -o Acquire::Retries=0 -o Acquire::ForceIPv4=true install -y -qq chromium >/dev/null 2>&1 \
    || sudo env DEBIAN_FRONTEND=noninteractive timeout 420 apt-get \
    -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 \
    -o Acquire::Retries=0 -o Acquire::ForceIPv4=true install -y -qq chromium-browser >/dev/null 2>&1 \
    || true
  for candidate in chromium chromium-browser; do
    if command -v "$candidate" >/dev/null 2>&1; then
      CHROME="$(command -v "$candidate")"
      break
    fi
  done
fi
[ -n "$CHROME" ] || { say "BROWSER_BOOT_FAIL: no chrome binary"; exit 1; }

# aiohttp powers the stream server. Only the 16 GB runner installs it; Cloud
# Shell never runs this script.
if ! python3 -c 'import aiohttp' >/dev/null 2>&1; then
  say "PIP_INSTALL: aiohttp"
  python3 -m pip install --quiet --disable-pip-version-check aiohttp >/dev/null 2>&1 \
    || python3 -m pip install --quiet --disable-pip-version-check --break-system-packages aiohttp >/dev/null 2>&1 \
    || python3 -m pip install --quiet --disable-pip-version-check --user aiohttp >/dev/null 2>&1 \
    || true
fi
python3 -c 'import aiohttp' >/dev/null 2>&1 \
  || { say "BROWSER_BOOT_FAIL: aiohttp missing (pip install aiohttp)"; exit 1; }
say "AIOHTTP_OK"

# --------------------------------------------------------------------------
# 2. restore the encrypted profile (best effort)
# --------------------------------------------------------------------------
say "BOOT_STAGE: profile"
mkdir -p /tmp/chrome-profile
rm -f /tmp/prof.enc /tmp/prof.tar.gz

if bash "${SCRIPT_DIR}/callback.sh" download_chunked browser_profiles \
      "profile_${PROFILE}.tar.gz.enc" /tmp/prof.enc >/dev/null 2>&1; then
  if [ -s /tmp/prof.enc ] && \
     timeout 90 openssl enc -d -aes-256-cbc -pbkdf2 -pass env:APPS_SCRIPT_TOKEN \
       -in /tmp/prof.enc -out /tmp/prof.tar.gz 2>/dev/null; then
    timeout 120 tar xzf /tmp/prof.tar.gz -C /tmp/chrome-profile 2>/dev/null || true
    say "PROFILE_RESTORED: ${PROFILE}"
  else
    say "PROFILE_RESTORE_SKIPPED"
  fi
else
  say "PROFILE_RESTORE_SKIPPED"
fi
rm -f /tmp/prof.enc /tmp/prof.tar.gz

# Stale singleton locks from a copied profile block a clean launch.
rm -f /tmp/chrome-profile/Singleton* 2>/dev/null || true
rm -f /tmp/chrome-profile/DevToolsActivePort 2>/dev/null || true

# --------------------------------------------------------------------------
# 3. X display (Chrome window host; frames come from CDP, not from X grabs)
# --------------------------------------------------------------------------
say "BOOT_STAGE: x"
export DISPLAY="$DISPLAY_NUM"

if ! ( command -v xdpyinfo >/dev/null 2>&1 && xdpyinfo -display "$DISPLAY_NUM" >/dev/null 2>&1 ); then
  Xvfb "$DISPLAY_NUM" -screen 0 1280x800x24 >/tmp/xvfb.log 2>&1 &
  sleep 1
fi

# --------------------------------------------------------------------------
# 4. Chrome with CDP, on the visible display
# --------------------------------------------------------------------------
say "BOOT_STAGE: chrome"
say "START_URL: ${START_URL}"
"$CHROME" \
  --user-data-dir=/tmp/chrome-profile \
  --remote-debugging-port="$CDP_PORT" \
  --remote-debugging-address=127.0.0.1 \
  --no-sandbox \
  --disable-dev-shm-usage \
  --disable-gpu \
  --no-first-run \
  --no-default-browser-check \
  --password-store=basic \
  --window-size=1280,800 \
  --window-position=0,0 \
  "$START_URL" \
  >/tmp/chrome.log 2>&1 &

CDP_OK=0
for _ in $(seq 1 45); do
  if curl -fsS --max-time 2 "http://127.0.0.1:${CDP_PORT}/json/version" >/dev/null 2>&1; then
    CDP_OK=1
    break
  fi
  sleep 1
done
if [ "$CDP_OK" -ne 1 ]; then
  say "BROWSER_BOOT_FAIL: chrome CDP not reachable"
  tail -5 /tmp/chrome.log 2>/dev/null || true
  exit 1
fi
say "CHROME_CDP_OK"

# --------------------------------------------------------------------------
# 5. CDP screencast stream server (replaces x11vnc + noVNC + websockify)
# --------------------------------------------------------------------------
say "BOOT_STAGE: stream"
STREAM_TOKEN="$(head -c 256 /dev/urandom | tr -dc 'A-Za-z0-9' | cut -c1-16)"
if [ "${#STREAM_TOKEN}" -ne 16 ]; then
  STREAM_TOKEN="$(openssl rand -hex 8)"
fi
echo "::add-mask::${STREAM_TOKEN}"
( umask 077; printf '%s\n' "$STREAM_TOKEN" > "$STREAM_TOKEN_FILE" )
chmod 600 "$STREAM_TOKEN_FILE"
unset STREAM_TOKEN

printf 'IDLE\n' > /tmp/ai_state.txt
rm -f /tmp/ai_go.flag /tmp/takeover.done

python3 "${SCRIPT_DIR}/chrome_ui.py" >/tmp/chrome_ui.log 2>&1 &
CHROME_UI_PID=$!
echo "$CHROME_UI_PID" > /tmp/chrome_ui.pid
say "CHROME_UI_PID: ${CHROME_UI_PID}"

STREAM_OK=0
for _ in $(seq 1 40); do
  if curl -fsS --max-time 2 "http://127.0.0.1:${STREAM_PORT}/health" >/dev/null 2>&1; then
    STREAM_OK=1
    break
  fi
  sleep 1
done
if [ "$STREAM_OK" -ne 1 ]; then
  say "BROWSER_BOOT_FAIL: chrome_ui /health not reachable"
  tail -8 /tmp/chrome_ui.log 2>/dev/null || true
  exit 1
fi
say "STREAM_LOCAL_OK"

# --------------------------------------------------------------------------
# 6. Browser control plane (Loopback 127.0.0.1:6081, bearer token 0600)
# --------------------------------------------------------------------------
say "BOOT_STAGE: control_plane"
SESSION_MODE="$(printf '%s' "${SESSION_MODE:-autonomous}" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9-')"
case "$SESSION_MODE" in
  autonomous|manual) ;;
  copilot|co-pilot) SESSION_MODE="co-pilot" ;;
  *) SESSION_MODE="autonomous" ;;
esac
# Manual intent (from the workflow Bootstrap prompt/fixture parser) always
# wins so the control plane and SESSION_READY stay on the same mode.
case "$(printf '%s' "${MANUAL_INTENT:-false}" | tr '[:upper:]' '[:lower:]')" in
  true|1|yes|on) SESSION_MODE="manual" ;;
esac
ALLOWED_DOMAINS="$(printf '%s' "${ALLOWED_DOMAINS:-}" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9.,*-' | cut -c1-500)"
AUDIT_TASK="$(printf '%s' "${BROWSER_AUDIT_TASK:-${TASK_ID:-}}" | tr -cd 'A-Za-z0-9_-' | cut -c1-60)"
if [ -z "$AUDIT_TASK" ]; then
  AUDIT_TASK="$(printf '%s' "${RUN_ID:-manual}" | tr -cd 'A-Za-z0-9_-' | cut -c1-60)"
fi
[ -n "$AUDIT_TASK" ] || AUDIT_TASK="manual"

CP_TOKEN="$(head -c 512 /dev/urandom | tr -dc 'A-Za-z0-9' | cut -c1-32)"
if [ "${#CP_TOKEN}" -ne 32 ]; then
  CP_TOKEN="$(openssl rand -hex 16)"
fi
echo "::add-mask::${CP_TOKEN}"
( umask 077; printf '%s\n' "$CP_TOKEN" > /tmp/cp.token )
chmod 600 /tmp/cp.token

SESSION_MODE="$SESSION_MODE" ALLOWED_DOMAINS="$ALLOWED_DOMAINS" AUDIT_TASK="$AUDIT_TASK" \
PROFILE="$PROFILE" python3 - <<'PY'
import json, os, time

session = {
    "task_id": os.environ["AUDIT_TASK"],
    "run_id": os.environ.get("RUN_ID", ""),
    "profile_name": os.environ["PROFILE"],
    "session_mode": os.environ["SESSION_MODE"],
    "allowed_domains": [d for d in os.environ.get("ALLOWED_DOMAINS", "").split(",") if d],
    "paused": False,
    "ttl_sec": int(os.environ.get("BROWSER_SESSION_TTL") or 20400),
    "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
fd = os.open("/tmp/cp_session.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    json.dump(session, fh)
PY
chmod 600 /tmp/cp_session.json

rm -rf "/tmp/browser_audit_${AUDIT_TASK}"
mkdir -p "/tmp/browser_audit_${AUDIT_TASK}"
chmod 700 "/tmp/browser_audit_${AUDIT_TASK}"

DOMAIN_POLICY_DIR="${DOMAIN_POLICY_DIR:-/tmp/artgen_domain_policy}" \
nohup python3 "${SCRIPT_DIR}/control_plane.py" serve \
  --host 127.0.0.1 --port 6081 \
  --token-file /tmp/cp.token \
  --session-file /tmp/cp_session.json \
  --policy-dir "${DOMAIN_POLICY_DIR:-/tmp/artgen_domain_policy}" \
  --audit-base /tmp \
  >/tmp/control_plane.log 2>&1 &
CP_PID=$!
echo "$CP_PID" > /tmp/control_plane.pid
say "CONTROL_PLANE_PID: ${CP_PID}"

CP_OK=0
for _ in $(seq 1 40); do
  if curl -fsS --max-time 2 -H "x-artgen-cp-token: ${CP_TOKEN}" \
       "http://127.0.0.1:6081/cp/state" >/dev/null 2>&1; then
    CP_OK=1
    break
  fi
  sleep 1
done
unset CP_TOKEN
if [ "$CP_OK" -ne 1 ]; then
  say "BROWSER_BOOT_FAIL: control_plane /cp/state not reachable"
  tail -8 /tmp/control_plane.log 2>/dev/null || true
  exit 1
fi
say "CONTROL_PLANE_OK"

say "BROWSER_BOOT_OK"
( umask 077; printf '%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > /tmp/browser_ready )
