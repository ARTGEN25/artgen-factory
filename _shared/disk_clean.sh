#!/usr/bin/env bash
# _shared/disk_clean.sh — reclaim runner disk before heavy work.
#
# Prints exactly one line:
#   DISK_FREE: <before>GB -> <after>GB          (cleaned)
#   DISK_FREE: <before>GB (clean skipped >=40GB) (already roomy)
# Everything else is silent on purpose (no paths, no apt noise).

set -uo pipefail

free_gb() {
  df -Pm / | awk 'NR==2 { printf "%d", $4 / 1024 }'
}

BEFORE="$(free_gb)"

# Runners already ship ~60-70GB free. Deleting the toolchains then costs more
# (a few minutes of I/O) than it returns, so only do it when space is tight.
if [ "${BEFORE:-0}" -ge 40 ]; then
  echo "DISK_FREE: ${BEFORE}GB (clean skipped >=40GB)"
  exit 0
fi

# Big, rebuildable toolchains that ARTGEN jobs do not need.
rm -rf /usr/share/dotnet 2>/dev/null || true
# The Android SDK is ~10 GB but APK builds need it; only drop it when the disk is
# genuinely critical, otherwise android_apk/web_to_apk jobs would start SDK-less.
if [ "${BEFORE:-0}" -lt 15 ]; then
  rm -rf /usr/local/lib/android 2>/dev/null || true
fi
rm -rf /opt/ghc 2>/dev/null || true
rm -rf /usr/local/.ghcup 2>/dev/null || true
rm -rf /usr/share/swift 2>/dev/null || true

sudo apt-get clean >/dev/null 2>&1 || true

AFTER="$(free_gb)"

echo "DISK_FREE: ${BEFORE}GB -> ${AFTER}GB"
