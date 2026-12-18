#!/usr/bin/env bash
# _shared/progress_emit.sh — throttled structured TASK_PROGRESS for workflows.
#
# usage: progress_emit.sh <stage> <step_index> <step_total> <step_label> <tier>
#
# Emits at most one milestone per stage transition and never more than once
# every 45s (state lives in /tmp so it spans workflow steps). Best-effort: a
# missing task/endpoint or a brain hiccup is silently ignored. Never prints
# tokens, URLs or raw responses.

set -uo pipefail

STAGE="${1:-agent}"
STEP_INDEX="${2:-0}"
STEP_TOTAL="${3:-0}"
STEP_LABEL="${4:-}"
TIER="${5:-fast}"

[ -n "${TASK_ID:-}" ] || exit 0
[ -n "${APPS_SCRIPT_URL:-}" ] || exit 0

sanitize() { printf '%s' "${1:-}" | tr -cd 'A-Za-z0-9_:.=-' | cut -c1-48; }
STAGE="$(sanitize "$STAGE")"; [ -n "$STAGE" ] || STAGE="agent"
STEP_LABEL="$(sanitize "$STEP_LABEL")"
TIER="$(printf '%s' "$TIER" | tr -cd 'A-Za-z0-9_-' | cut -c1-16)"; [ -n "$TIER" ] || TIER="fast"
STEP_INDEX="$(printf '%s' "$STEP_INDEX" | tr -cd '0-9' | cut -c1-3)"; [ -n "$STEP_INDEX" ] || STEP_INDEX=0
STEP_TOTAL="$(printf '%s' "$STEP_TOTAL" | tr -cd '0-9' | cut -c1-3)"; [ -n "$STEP_TOTAL" ] || STEP_TOTAL=0

KEY_FILE="/tmp/artgen_progress.key"
TS_FILE="/tmp/artgen_progress.ts"
START_FILE="/tmp/artgen_progress.start"
KEY="${STAGE}:${STEP_INDEX}:${STEP_LABEL}"
NOW="$(date +%s)"

if [ -f "$KEY_FILE" ] && [ "$(cat "$KEY_FILE" 2>/dev/null || true)" = "$KEY" ]; then
  exit 0
fi
if [ -f "$TS_FILE" ]; then
  LAST="$(cat "$TS_FILE" 2>/dev/null || echo 0)"
  case "$LAST" in ''|*[!0-9]*) LAST=0 ;; esac
  if [ $(( NOW - LAST )) -lt 45 ]; then
    exit 0
  fi
fi

if [ ! -f "$START_FILE" ]; then
  printf '%s' "$NOW" > "$START_FILE"
fi
START="$(cat "$START_FILE" 2>/dev/null || echo "$NOW")"
case "$START" in ''|*[!0-9]*) START="$NOW" ;; esac
ELAPSED=$(( NOW - START )); [ "$ELAPSED" -ge 0 ] || ELAPSED=0

printf '%s' "$KEY" > "$KEY_FILE"
printf '%s' "$NOW" > "$TS_FILE"

SAFE_TASK="$(printf '%s' "$TASK_ID" | tr -cd 'A-Za-z0-9._:-')"
[ -n "$SAFE_TASK" ] || exit 0
SAFE_PROJECT="$(printf '%s' "${PROJECT_NAME:-}" | tr -cd 'A-Za-z0-9_-')"

BODY="$(printf '{"event_type":"TASK_PROGRESS","task_id":"%s","stage":"%s","elapsed_sec":%s,"step_index":%s,"step_total":%s,"step_label":"%s","tier":"%s","project_name":"%s","source":"workflow"}' \
  "$SAFE_TASK" "$STAGE" "$ELAPSED" "$STEP_INDEX" "$STEP_TOTAL" "$STEP_LABEL" "$TIER" "$SAFE_PROJECT")"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
timeout 25 bash "$HERE/callback.sh" post "$BODY" >/dev/null 2>&1 || true
exit 0
