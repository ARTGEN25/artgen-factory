#!/usr/bin/env bash
# _shared/model_tier.sh — stakes-aware model tiering + strong-call circuit breaker.
#
# Source this file, then call:
#   select_stage_model <stage>
# It sets SELECTED_MODEL, SELECTED_FALLBACK, SELECTED_TIER, SELECTED_REASON
# (and MODEL / FALLBACK_MODEL for older callers) and logs exactly one
# secret-free line:
#   TIER_SELECTED stage=<stage> tier=<strong|fast> model=<id> reason=<...>
#
# Policy (Batch B1 Phase 1):
#   strong stages : architect | agent | repair_final (Repair #2)
#                   Ask the Brain QUOTA_CHECK first (through callback.sh post).
#                   allowed:true          -> STRONG_MODEL + STRONG_FALLBACK (policy)
#                   allowed:false         -> FAST model (circuit_breaker)
#                   offline / no token   -> FAST model (offline_fallback)
#   fast stages   : builder | repair_1 | boilerplate (and anything unknown)
#                   FAST_MODEL directly, ZERO Brain call (policy).

FAST_MODEL="${FAST_MODEL:-opencode/deepseek-v4.1-flash-free}"
FAST_FALLBACK="${FAST_FALLBACK:-opencode/deepseek-v4.1-flash-free,google/gemini-3.5-flash-lite}"
STRONG_MODEL="${STRONG_MODEL:-google/gemini-3.8-flash}"
# Fall back to the free opencode workhorse first. Another Google model shares
# the same Free Tier request/day cap and just repeats the rate-limit loop that
# hung run 50651441787; keep gemini-3.5-flash-lite only as a last resort.
STRONG_FALLBACK="${STRONG_FALLBACK:-opencode/deepseek-v4.1-flash-free,google/gemini-3.5-flash-lite}"
MODEL_TIER_TIMEOUT="${MODEL_TIER_TIMEOUT:-30}"

SELECTED_MODEL="$FAST_MODEL"
SELECTED_FALLBACK="$FAST_FALLBACK"
SELECTED_TIER="fast"
SELECTED_REASON="policy"

_tier_log() {
  if declare -F log >/dev/null 2>&1; then
    log "$*"
  else
    printf '%s\n' "$*"
  fi
}

_tier_emit() {
  local stage="$1" tier="$2" model="$3" reason="$4"
  _tier_log "TIER_SELECTED stage=$stage tier=$tier model=$model reason=$reason"
}

select_stage_model() {
  local stage raw_stage cb resp json allowed
  stage="$(printf '%s' "${1:-unknown}" | tr '[:upper:]' '[:lower:]')"
  [ -n "$stage" ] || stage="unknown"

  SELECTED_MODEL="$FAST_MODEL"
  SELECTED_FALLBACK="$FAST_FALLBACK"
  SELECTED_TIER="fast"
  SELECTED_REASON="policy"

  case "$stage" in
    architect|agent|repair_final) ;;
    *)
      # builder / repair_1 / boilerplate / unknown: fast, no Brain call.
      MODEL="$SELECTED_MODEL"
      FALLBACK_MODEL="$SELECTED_FALLBACK"
      _tier_emit "$stage" "$SELECTED_TIER" "$SELECTED_MODEL" "$SELECTED_REASON"
      return 0
      ;;
  esac

  if [ -z "${APPS_SCRIPT_URL:-}" ] || [ -z "${APPS_SCRIPT_TOKEN:-}" ]; then
    SELECTED_REASON="offline_fallback"
    MODEL="$SELECTED_MODEL"
    FALLBACK_MODEL="$SELECTED_FALLBACK"
    _tier_emit "$stage" "$SELECTED_TIER" "$SELECTED_MODEL" "$SELECTED_REASON"
    return 0
  fi

  cb="${MODEL_TIER_CALLBACK:-}"
  if [ -z "$cb" ]; then
    if [ -n "${REPO_ROOT:-}" ]; then
      cb="$REPO_ROOT/_shared/callback.sh"
    else
      cb="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/callback.sh"
    fi
  fi
  if [ ! -f "$cb" ]; then
    SELECTED_REASON="offline_fallback"
    MODEL="$SELECTED_MODEL"
    FALLBACK_MODEL="$SELECTED_FALLBACK"
    _tier_emit "$stage" "$SELECTED_TIER" "$SELECTED_MODEL" "$SELECTED_REASON"
    return 0
  fi

  raw_stage="$(printf '%s' "$stage" | tr -cd 'A-Za-z0-9_.:-')"
  resp="$(CALLBACK_POST_JSON=1 timeout -k 3 "$MODEL_TIER_TIMEOUT" \
    bash "$cb" post "{\"event_type\":\"QUOTA_CHECK\",\"stage\":\"$raw_stage\"}" \
    2>/dev/null || true)"
  json="$(printf '%s\n' "$resp" | sed -n 's/^CALLBACK_JSON=//p' | tail -n 1)"

  allowed=""
  if [ -n "$json" ]; then
    allowed="$(printf '%s' "$json" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
if isinstance(d, dict):
    v = d.get("allowed")
    if v is True:
        print("true")
    elif v is False:
        print("false")
' 2>/dev/null || true)"
  fi

  if [ "$allowed" = "true" ]; then
    SELECTED_MODEL="$STRONG_MODEL"
    SELECTED_FALLBACK="$STRONG_FALLBACK"
    SELECTED_TIER="strong"
    SELECTED_REASON="policy"
  elif [ "$allowed" = "false" ]; then
    SELECTED_MODEL="$FAST_MODEL"
    SELECTED_FALLBACK="$FAST_FALLBACK"
    SELECTED_TIER="fast"
    SELECTED_REASON="circuit_breaker"
  else
    SELECTED_MODEL="$FAST_MODEL"
    SELECTED_FALLBACK="$FAST_FALLBACK"
    SELECTED_TIER="fast"
    SELECTED_REASON="offline_fallback"
  fi

  MODEL="$SELECTED_MODEL"
  FALLBACK_MODEL="$SELECTED_FALLBACK"
  _tier_emit "$stage" "$SELECTED_TIER" "$SELECTED_MODEL" "$SELECTED_REASON"
  return 0
}
