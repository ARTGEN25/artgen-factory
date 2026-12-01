#!/usr/bin/env bash
# _shared/browser_boot.sh — visible Chrome + VNC on a headless runner.
#
# Brings up, in order: packages, profile restore, Xvfb :99, openbox, Chrome with
# CDP on 127.0.0.1:9222, x11vnc on 5900 and noVNC/websockify on 6080.
#
# The VNC PIN is generated here, masked immediately and written to
# /tmp/vnc.pin (0600). It is never echoed.
#
# Env: PROFILE_NAME (default "default"), APPS_SCRIPT_URL, APPS_SCRIPT_TOKEN.

set -uo pipefail

PROFILE="${PROFILE_NAME:-default}"
DISPLAY_NUM=":99"
CDP_PORT=9222
VNC_PORT=5900
NOVNC_PORT=6080

say() { echo "$*"; }

# --------------------------------------------------------------------------
# 1. packages
# --------------------------------------------------------------------------
say "BOOT_STAGE: packages"
need_pkgs=()
command -v Xvfb      >/dev/null 2>&1 || need_pkgs+=(xvfb)
command -v openbox   >/dev/null 2>&1 || need_pkgs+=(openbox)
command -v x11vnc    >/dev/null 2>&1 || need_pkgs+=(x11vnc)
command -v websockify >/dev/null 2>&1 || need_pkgs+=(websockify)
[ -f /usr/share/novnc/vnc.html ] || need_pkgs+=(novnc)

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

if [ ! -f /usr/share/novnc/vnc.html ]; then
  say "BROWSER_BOOT_FAIL: novnc missing"
  exit 1
fi

# --------------------------------------------------------------------------
# 2. restore the encrypted profile (best effort)
# --------------------------------------------------------------------------
say "BOOT_STAGE: profile"
mkdir -p /tmp/chrome-profile
rm -f /tmp/prof.enc /tmp/prof.tar.gz

if bash _shared/callback.sh download_small browser_profiles \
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
# 3. X + window manager
# --------------------------------------------------------------------------
say "BOOT_STAGE: x"
export DISPLAY="$DISPLAY_NUM"

if ! ( command -v xdpyinfo >/dev/null 2>&1 && xdpyinfo -display "$DISPLAY_NUM" >/dev/null 2>&1 ); then
  Xvfb "$DISPLAY_NUM" -screen 0 1280x800x24 >/tmp/xvfb.log 2>&1 &
  sleep 1
fi

openbox >/tmp/openbox.log 2>&1 &
sleep 0.5

# --------------------------------------------------------------------------
# 4. Chrome with CDP, on the visible display
# --------------------------------------------------------------------------
"$CHROME" \
  --user-data-dir=/tmp/chrome-profile \
  --remote-debugging-port="$CDP_PORT" \
  --remote-debugging-address=127.0.0.1 \
  --no-sandbox \
  --disable-dev-shm-usage \
  --no-first-run \
  --no-default-browser-check \
  --password-store=basic \
  --window-size=1280,800 \
  --window-position=0,0 \
  about:blank \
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
# 5. VNC + noVNC
# --------------------------------------------------------------------------
VNC_PIN="$(head -c 128 /dev/urandom | tr -dc 'A-Za-z0-9' | cut -c1-8)"
if [ "${#VNC_PIN}" -ne 8 ]; then
  VNC_PIN="$(openssl rand -hex 4)"
fi
echo "::add-mask::${VNC_PIN}"
( umask 077; printf '%s\n' "$VNC_PIN" > /tmp/vnc.pin )
chmod 600 /tmp/vnc.pin

rm -f /tmp/vnc.pass
timeout 30 x11vnc -storepasswd "$VNC_PIN" /tmp/vnc.pass >/tmp/x11vnc_store.log 2>&1 </dev/null
chmod 600 /tmp/vnc.pass

x11vnc -display "$DISPLAY_NUM" -rfbauth /tmp/vnc.pass -rfbport "$VNC_PORT" \
  -localhost -forever -shared -noxdamage -nolookup -nopw \
  >/tmp/x11vnc.log 2>&1 &
sleep 1

websockify --web=/usr/share/novnc "127.0.0.1:${NOVNC_PORT}" "127.0.0.1:${VNC_PORT}" \
  >/tmp/websockify.log 2>&1 &

NOVNC_OK=0
for _ in $(seq 1 30); do
  if curl -fsS --max-time 2 "http://127.0.0.1:${NOVNC_PORT}/vnc.html" >/dev/null 2>&1; then
    NOVNC_OK=1
    break
  fi
  sleep 1
done
if [ "$NOVNC_OK" -ne 1 ]; then
  say "BROWSER_BOOT_FAIL: novnc not reachable"
  exit 1
fi

say "NOVNC_LOCAL_OK"
say "BROWSER_BOOT_OK"
( umask 077; printf '%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > /tmp/browser_ready )
