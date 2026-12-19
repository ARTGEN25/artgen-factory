#!/usr/bin/env bash
# _shared/browser_save.sh — snapshot the live Chrome profile back to Drive.
#
# The profile is copied out of /tmp/chrome-profile, stripped of caches and lock
# files, encrypted with the Apps Script token and uploaded to the
# `browser_profiles` Drive subfolder as profile_<name>.tar.gz.enc.
#
# Upload uses callback.sh upload_chunked (resumable Content-Range slices), so
# profiles larger than the old 2.2MB single-PUT ceiling are saved intact.
#
# Env: PROFILE_NAME (default "default"), APPS_SCRIPT_URL, APPS_SCRIPT_TOKEN.

set -uo pipefail

PROFILE="${PROFILE_NAME:-default}"
SRC="/tmp/chrome-profile"
WORK="/tmp/prof_clean"
TAR="/tmp/prof.tar.gz"
OUT="/tmp/prof_out.enc"
REMOTE="profile_${PROFILE}.tar.gz.enc"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

[ -d "$SRC" ] || { echo "PROFILE_SAVE_SKIPPED: no profile directory"; exit 0; }

# A run that never reached a usable browser must not overwrite a good profile
# with an empty one (cancelled boot, apt failure, chrome crash).
if [ ! -f /tmp/browser_ready ]; then
  echo "PROFILE_SAVE_SKIPPED: browser never booted"
  exit 0
fi

if [ ! -f "$SRC/Default/Preferences" ] && [ ! -f "$SRC/Local State" ]; then
  echo "PROFILE_SAVE_SKIPPED: profile has no chrome state"
  exit 0
fi

cleanup_paths() {
  rm -rf "$WORK" "$TAR" "$OUT" 2>/dev/null || true
}
trap cleanup_paths EXIT

size_of() { wc -c < "$1" 2>/dev/null | tr -d ' '; }

# --------------------------------------------------------------------------
# 1. copy the profile somewhere safe to cut
# --------------------------------------------------------------------------
rm -rf "$WORK"
mkdir -p "$WORK"
if command -v rsync >/dev/null 2>&1; then
  rsync -a "$SRC"/ "$WORK"/ 2>/dev/null || cp -a "$SRC"/. "$WORK"/ 2>/dev/null || true
else
  cp -a "$SRC"/. "$WORK"/ 2>/dev/null || true
fi

# Locks and crash state confuse the next launch and are pure bloat.
find "$WORK" -maxdepth 2 \( -name 'Singleton*' -o -name 'DevToolsActivePort' \) \
  -exec rm -rf {} + 2>/dev/null || true
rm -rf "$WORK"/Crashpad "$WORK"/Default/Crashpad "$WORK"/BrowserMetrics 2>/dev/null || true
find "$WORK" -maxdepth 3 -name '*.log' -delete 2>/dev/null || true

# --------------------------------------------------------------------------
# 2. pruning: caches and throwaway stores (no size-based abort)
# --------------------------------------------------------------------------
STAGE1=(
  "Default/Cache" "Cache" "Default/Code Cache" "Code Cache"
  "Default/GPUCache" "GPUCache" "Default/DawnCache" "Default/DawnGraphiteCache"
  "Default/GrShaderCache" "GrShaderCache" "Default/ShaderCache" "ShaderCache"
  "Default/GraphiteDawnCache" "GraphiteDawnCache"
  "Default/Service Worker/CacheStorage" "Default/Service Worker/ScriptCache"
  "Default/Media Cache" "Default/Application Cache"
  "Default/Session Storage" "Default/Sessions" "Default/Session Storage/LOCK"
  "Default/Extensions" "Default/Extension State" "Default/Local Extension Settings"
  "Default/Safe Browsing" "Default/Safe Browsing Network" "Safe Browsing"
  "component_crx_cache" "extensions_crx_cache" "optimization_guide_model_store"
  "optimization_guide_hint_cache_store" "OptimizationHints"
  "Segmentation Platform" "SmartScreen" "CertificateRevoker"
  "blob_storage" "Default/blob_storage" "BudgetDatabase" "Default/BudgetDatabase"
  "AutofillStrikeDatabase" "Default/AutofillStrikeDatabase"
  "Site Characteristics Database" "Default/Site Characteristics Database"
  "ZxcvbnData" "MEIPreload" "Default/MEIPreload"
  "Default/History" "Default/History Provider Cache" "Default/Top Sites"
  "Default/Visited Links" "Default/Favicons" "Default/Network Action Predictor"
  "Default/Reporting and NEL" "Default/Shared Dictionary" "Default/WebrtcLogs"
  "Default/GCM Store" "Default/Sync Data" "Default/LevelDB" "Default/databases"
  "Default/Pepper Data" "Default/Platform Notifications"
)
for rel in "${STAGE1[@]}"; do
  rm -rf "$WORK/$rel" 2>/dev/null || true
done

# --------------------------------------------------------------------------
# 3. pack + encrypt
# --------------------------------------------------------------------------
rm -f "$TAR"
if ! tar czf "$TAR" -C "$WORK" . 2>/dev/null || [ ! -s "$TAR" ]; then
  echo "PROFILE_SAVE_FAIL: could not pack profile"
  exit 1
fi

if ! openssl enc -aes-256-cbc -pbkdf2 -pass env:APPS_SCRIPT_TOKEN \
       -in "$TAR" -out "$OUT" 2>/dev/null; then
  echo "PROFILE_SAVE_FAIL: encryption failed"
  exit 1
fi
chmod 600 "$OUT" 2>/dev/null || true

# --------------------------------------------------------------------------
# 4. resumable chunked upload (no 2.2MB abort)
# --------------------------------------------------------------------------
if ! bash "${SCRIPT_DIR}/callback.sh" upload_chunked browser_profiles \
       "$OUT" "$REMOTE" application/octet-stream; then
  echo "PROFILE_SAVE_FAIL: upload failed"
  exit 1
fi

echo "PROFILE_SAVED: ${REMOTE} ($(size_of "$OUT") bytes)"
