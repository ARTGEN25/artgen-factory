#!/usr/bin/env bash
# _shared/disk_clean.sh — reclaim runner disk before heavy work.
#
# Prints exactly one line:  DISK_FREE: <before>GB -> <after>GB
# Everything else is silent on purpose (no paths, no apt noise).

set -uo pipefail

free_gb() {
  df -Pm / | awk 'NR==2 { printf "%d", $4 / 1024 }'
}

BEFORE="$(free_gb)"

# Big, rebuildable toolchains that ARTGEN jobs do not need.
rm -rf /usr/share/dotnet 2>/dev/null || true
rm -rf /usr/local/lib/android 2>/dev/null || true
rm -rf /opt/ghc 2>/dev/null || true
rm -rf /usr/local/.ghcup 2>/dev/null || true
rm -rf /usr/share/swift 2>/dev/null || true

sudo apt-get clean >/dev/null 2>&1 || true

AFTER="$(free_gb)"

echo "DISK_FREE: ${BEFORE}GB -> ${AFTER}GB"
