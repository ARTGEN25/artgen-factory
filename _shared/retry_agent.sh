#!/usr/bin/env bash
# _shared/retry_agent.sh — one agent call, bounded retries, model fallback.
#
#   retry_agent.sh --stage architect --prompt /tmp/p.txt --dir /tmp/work \
#                  --model google/gemini-3.5-flash-lite \
#                  --fallback opencode/deepseek-v4.1-flash-free \
#                  --timeout 900 --log /tmp/build.log [--config /tmp/oc.json]
#
# Why
# ---
# `opencode run` fails in three shapes that used to kill a whole build:
#   * provider rate limit (429 / RESOURCE_EXHAUSTED) — retry on another model,
#   * upstream 502/503 or an empty response — retry with backoff,
#   * a hard failure (bad code, missing dep, auth) — do not burn time.
# This wrapper retries ONLY the transient shapes (max 3 attempts, 5s -> 12s
# backoff), switches to the fallback model when the primary is rate-limited or
# times out, and records the outcome in /tmp/artgen_diag.json through
# _shared/diag.py so the workflow can tag TASK_RESULT with [CODE=...].
#
# Output contract
#   * agent output is streamed to stdout and appended to --log (same as before)
#   * a side file (--side, default /tmp/artgen_diag.stage) holds shell vars:
#       DIAG_CODE=... DIAG_ATTEMPTS=N DIAG_MODEL=... DIAG_RC=N DIAG_OUT=...
#     so a caller can `source` it without parsing stdout
#   * exit status = last attempt's exit status (0 only on success)
#
# Never prints tokens or URLs: diag.py sanitizes every detail string.

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIAG_PY="$HERE/diag.py"

STAGE="agent"
PROMPT_FILE=""
WORK_DIR="."
TIMEOUT=""
MODEL="${MODEL:-opencode/deepseek-v4.1-flash-free}"
FALLBACK="${FALLBACK_MODEL:-opencode/deepseek-v4.1-flash-free}"
LOG=""
CONFIG=""
SIDE="/tmp/artgen_diag.stage"
STALL="0"
MAX_ATTEMPTS=3
EXTRA_ARGS=()
# Poll interval for the progress watcher (seconds). Tests override this to
# exercise stall/timeout/rate-limit kills without waiting 10s per tick.
POLL_SEC="${RETRY_AGENT_POLL_SEC:-10}"
case "$POLL_SEC" in ''|*[!0-9]*|0) POLL_SEC=10 ;; esac

while [ "$#" -gt 0 ]; do
  case "$1" in
    --stage) STAGE="${2:-}"; shift 2 ;;
    --prompt) PROMPT_FILE="${2:-}"; shift 2 ;;
    --dir) WORK_DIR="${2:-}"; shift 2 ;;
    --timeout) TIMEOUT="${2:-}"; shift 2 ;;
    --model) MODEL="${2:-}"; shift 2 ;;
    --fallback) FALLBACK="${2:-}"; shift 2 ;;
    --log) LOG="${2:-}"; shift 2 ;;
    --config) CONFIG="${2:-}"; shift 2 ;;
    --side) SIDE="${2:-}"; shift 2 ;;
    --max-attempts) MAX_ATTEMPTS="${2:-3}"; shift 2 ;;
    --stall-timeout) STALL="${2:-0}"; shift 2 ;;
    --) shift; EXTRA_ARGS=("$@"); break ;;
    *) echo "retry_agent: unknown argument '$1'" >&2; exit 2 ;;
  esac
done

[ -n "$PROMPT_FILE" ] && [ -f "$PROMPT_FILE" ] || {
  echo "retry_agent: --prompt file missing" >&2; exit 2
}
[ -d "$WORK_DIR" ] || { echo "retry_agent: --dir '$WORK_DIR' not found" >&2; exit 2; }
[ -n "$LOG" ] || LOG="/tmp/retry_agent.log"
mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
: >> "$LOG" 2>/dev/null || true
case "$MAX_ATTEMPTS" in
  ''|*[!0-9]*) MAX_ATTEMPTS=3 ;;
  *)
    if [ "$MAX_ATTEMPTS" -lt 1 ]; then MAX_ATTEMPTS=3; fi
    if [ "$MAX_ATTEMPTS" -gt 3 ]; then MAX_ATTEMPTS=3; fi
    ;;
esac

OPENCODE_BIN="${OPENCODE_BIN:-opencode}"
PROMPT_TEXT="$(cat "$PROMPT_FILE")"

# Model chain: primary first, then each fallback that differs, and the primary
# again as the last resort so a two-model chain still gets a third attempt.
IFS=',' read -r -a FB_LIST <<< "$FALLBACK"
MODELS=("$MODEL")
for m in "${FB_LIST[@]:-}"; do
  m="$(printf '%s' "$m" | sed 's/^ *//; s/ *$//')"
  [ -n "$m" ] || continue
  [ "$m" = "$MODEL" ] && continue
  MODELS+=("$m")
done
# A fallback that turns out to be unauthorised must not consume the last
# attempt: close the chain with the primary so the final retry goes home.
while [ "${#MODELS[@]}" -lt "$MAX_ATTEMPTS" ]; do
  MODELS+=("$MODEL")
done

log_line() { printf '%s\n' "$*" | tee -a "$LOG"; }

OUT_FILE="$(mktemp /tmp/retry_agent_out.XXXXXX)" || exit 2
FAIL_SNAPSHOT="/tmp/artgen_agent_fail.log"
MAIN_PID="${BASHPID:-$$}"
cleanup() {
  # Background subshells inherit the EXIT trap until they run `trap - EXIT`;
  # if one is killed first (or exits while still holding the trap), it must
  # never delete or snapshot the parent's OUT_FILE. `exit 0` (not `return 0`)
  # leaves the trap immediately instead of continuing the function.
  if [ "${BASHPID:-$$}" != "$MAIN_PID" ]; then
    exit 0
  fi
  # Keep the last failing output on disk for a human; drop the scratch copy.
  if [ "${CODE:-}" != "OK" ] && [ -s "$OUT_FILE" ]; then
    cp -f "$OUT_FILE" "$FAIL_SNAPSHOT" 2>/dev/null || true
  fi
  rm -f "$OUT_FILE"
}
trap cleanup EXIT

ATTEMPTS=0
MODEL_USED="$MODEL"
CODE="ERR_UNKNOWN"
RC=1
TRANSIENT_RE='\b(429|502|503)\b|resource[_ ]exhausted|rate[_ ]?limit|timed out|timeout|deadline exceeded|overloaded'

# timeout(1) only signals its DIRECT child. `opencode run` spawns npm/node/
# esbuild/pty children that inherit the output pipe, so the old
# `timeout N opencode | tee` pipeline never returned after a hang and the whole
# job died on the 30-minute GitHub cap (run 48960218826). Run the agent as its
# own process group (bash job control) and kill the GROUP on timeout.
run_bounded() {
  local secs="$1"; shift
  local flag="/tmp/retry_agent_timeout.$$"
  local marker="/tmp/retry_agent_marker.$$"
  local progress="/tmp/retry_agent_progress.$$"
  local tail_pid="" killer_pid="" rc=0
  rm -f "$flag"
  : > "$OUT_FILE"
  : > "$marker"
  date +%s > "$progress"

  set -m
  (
    # Child shells must never inherit the parent's EXIT cleanup trap, or a
    # fast-finishing killer/tail subshell deletes OUT_FILE before we read it.
    trap - EXIT
    cd "$WORK_DIR" || exit 1
    if [ -n "$CONFIG" ] && [ -s "$CONFIG" ]; then
      export OPENCODE_CONFIG="$CONFIG"
    fi
    exec "$@"
  ) >"$OUT_FILE" 2>&1 </dev/null &
  local pgid=$!
  set +m

  local log_lines_before
  log_lines_before="$(wc -l < "$LOG" 2>/dev/null || echo 0)"

  # Live log stream that never owns the agent's stdout: killing the agent can
  # no longer leave `tee` blocked on an inherited pipe.
  (
    trap - EXIT
    tail --pid="$pgid" -n +1 -f "$OUT_FILE" 2>/dev/null | sed -u 's/^/[agent] /' >>"$LOG"
  ) >/dev/null 2>&1 &
  tail_pid=$!

  # Wall clock is the WRONG stop signal for a coding agent. Run 48982017722
  # killed three productive builder turns at exactly 720s: the tree gained
  # 15 real file edits, yet every attempt was reported ERR_TIMEOUT. What
  # matters is PROGRESS, so the watcher below kills the group only when
  #   * no file in the work tree changed for STALL seconds, or
  #   * the hard cap is reached.
  # A silent 12-minute think with no writes is still treated as a hang; a
  # 20-minute turn that keeps editing is allowed to finish.
  if true; then
    (
      trap - EXIT
      local start_ts now last seen idle
      start_ts="$(date +%s)"
      while kill -0 "$pgid" 2>/dev/null; do
        sleep "$POLL_SEC"
        now="$(date +%s)"
        # Provider quota/high-demand loops are not progress. opencode retries
        # inside one turn, so the process can sit for the whole wall budget
        # (run 50651441787 burned 1200s on gemini-3.8-flash's 20/day Free Tier
        # limit). Abort this model attempt early so fallback can take over.
        if grep -qiE 'rate limit exceeded for model' "$OUT_FILE" 2>/dev/null; then
          echo "rate_limit:quota_exhausted" > "$flag"
          break
        fi
        provider_retries="$(grep -ciE 'currently experiencing high demand|retrying \(attempt [0-9]+\)' "$OUT_FILE" 2>/dev/null || true)"
        case "$provider_retries" in ''|*[!0-9]*) provider_retries=0 ;; esac
        if [ "$provider_retries" -ge 2 ]; then
          echo "rate_limit:provider_retry_loop" > "$flag"
          break
        fi
        # 1) streamed output growth counts as progress
        if [ -s "$OUT_FILE" ] && [ "$OUT_FILE" -nt "$marker" ]; then
          date +%s > "$progress"
          : > "$marker"
        fi
        # 2) any tracked file newer than the marker counts as progress
        if find "$WORK_DIR" \
              \( -name node_modules -o -name .git -o -name dist -o -name .venv -o -name build \) -prune \
              -o -type f -newer "$marker" -print -quit 2>/dev/null | grep -q .; then
          date +%s > "$progress"
          : > "$marker"
        fi
        last="$(cat "$progress" 2>/dev/null || echo "$now")"
        idle=$((now - last))
        if [ "${STALL:-0}" -gt 0 ] 2>/dev/null && [ "$idle" -ge "$STALL" ]; then
          echo "stall:${idle}s" > "$flag"
          break
        fi
        if [ "${secs:-0}" -gt 0 ] 2>/dev/null && [ $((now - start_ts)) -ge "$secs" ]; then
          echo "timeout:${secs}s" > "$flag"
          break
        fi
      done
      if [ -s "$flag" ]; then
        echo "[retry_agent] killing process group $(cat "$flag")" >&2
        kill -TERM -"$pgid" 2>/dev/null || true
        sleep 10
        kill -KILL -"$pgid" 2>/dev/null || true
      fi
    ) >/dev/null 2>&1 &
    killer_pid=$!
  fi

  wait "$pgid"; rc=$?

  [ -n "$killer_pid" ] && kill "$killer_pid" 2>/dev/null || true
  sleep 1
  [ -n "$tail_pid" ] && kill "$tail_pid" 2>/dev/null || true
  [ -n "$tail_pid" ] && wait "$tail_pid" 2>/dev/null || true

  if [ -s "$flag" ]; then
    rc=124
    KILL_REASON="$(cat "$flag" 2>/dev/null || echo timeout)"
  fi

  # Observability: a Node process block-buffers stdout when it is not a TTY, so
  # `opencode run` can produce a full transcript that the live `tail` never
  # sees. That is how three 12-minute builder turns looked like total silence.
  # If nothing was streamed, dump what was captured so the log explains itself.
  local log_lines_after
  log_lines_after="$(wc -l < "$LOG" 2>/dev/null || echo 0)"
  if [ "$log_lines_after" -le "$log_lines_before" ] && [ -s "$OUT_FILE" ]; then
    printf '%s\n' "[retry_agent] agent streamed nothing live; dumping buffered output (first 400 lines):" >>"$LOG"
    sed -n '1,400p' "$OUT_FILE" | sed 's/^/[agent] /' >>"$LOG"
  fi

  rm -f "$flag" "$marker" "$progress"
  return "$rc"
}

while [ "$ATTEMPTS" -lt "$MAX_ATTEMPTS" ]; do
  ATTEMPTS=$((ATTEMPTS + 1))
  idx=$((ATTEMPTS - 1))
  [ "$idx" -ge "${#MODELS[@]}" ] && idx=$((${#MODELS[@]} - 1))
  MODEL_USED="${MODELS[$idx]}"

  log_line "[retry_agent] stage=$STAGE attempt=$ATTEMPTS/$MAX_ATTEMPTS model=$MODEL_USED"

  : > "$OUT_FILE"
  KILL_REASON=""
  run_bounded "$TIMEOUT" "$OPENCODE_BIN" run --auto --model "$MODEL_USED" "$PROMPT_TEXT" "${EXTRA_ARGS[@]}"
  RC=$?

  if [ "$RC" -eq 124 ] && [ -n "${KILL_REASON:-}" ]; then
    log_line "[retry_agent] stage=$STAGE attempt=$ATTEMPTS killed by $KILL_REASON"
  fi

  if [ "$RC" -eq 0 ] && [ -s "$OUT_FILE" ]; then
    CODE="OK"
    break
  fi

  if [ "$RC" -eq 124 ]; then
    case "${KILL_REASON:-}" in
      rate_limit:*) CODE="ERR_RATE_LIMIT" ;;
      *)            CODE="ERR_TIMEOUT" ;;
    esac
  elif [ "$RC" -eq 0 ]; then
    # Exit 0 but nothing came back: treat as a transient empty response.
    CODE="ERR_UNKNOWN"
  else
    CODE="$(python3 "$DIAG_PY" classify "$OUT_FILE" 2>/dev/null || echo ERR_UNKNOWN)"
  fi

  if [ "$RC" -eq 0 ]; then
    TRANSIENT=1
  elif [ ! -s "$OUT_FILE" ]; then
    # Silent non-zero exit (zero stdout/stderr) is a CLI/provider hiccup, not
    # a code verdict. Retrying on the fallback model prevents a whole stage
    # from failing in seconds (run 49853116015: architect+builder dead in 12s).
    TRANSIENT=1
  elif printf '%s' "$CODE" | grep -qE 'ERR_RATE_LIMIT|ERR_TIMEOUT'; then
    TRANSIENT=1
  elif grep -qEi "$TRANSIENT_RE" "$OUT_FILE" 2>/dev/null; then
    TRANSIENT=1
  else
    TRANSIENT=0
  fi

  if [ "$TRANSIENT" -ne 1 ]; then
    log_line "[retry_agent] non-transient failure code=$CODE rc=$RC — not retrying"
    break
  fi
  if [ "$ATTEMPTS" -ge "$MAX_ATTEMPTS" ]; then
    break
  fi

  if [ "$ATTEMPTS" -eq 1 ]; then
    BACKOFF=5
  else
    BACKOFF=12
  fi
  log_line "[retry_agent] transient failure code=$CODE rc=$RC — retry in ${BACKOFF}s with next model"
  sleep "$BACKOFF"
done

DETAIL="$(tail -c 4000 "$OUT_FILE" 2>/dev/null | DIAG_PY="$DIAG_PY" python3 -c '
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("diag", os.environ["DIAG_PY"])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
print(mod.sanitize(sys.stdin.read()))' 2>/dev/null || true)"
[ -n "${KILL_REASON:-}" ] && DETAIL="killed=$KILL_REASON | $DETAIL"
[ -z "$DETAIL" ] && DETAIL="agent produced no output (rc=$RC)"
python3 "$DIAG_PY" set --code "$CODE" --stage "$STAGE" \
  --model "$MODEL_USED" --attempts "$ATTEMPTS" --detail "$DETAIL" >>"$LOG" 2>&1 || true

{
  printf 'DIAG_CODE=%q\n' "$CODE"
  printf 'DIAG_ATTEMPTS=%q\n' "$ATTEMPTS"
  printf 'DIAG_MODEL=%q\n' "$MODEL_USED"
  printf 'DIAG_RC=%q\n' "$RC"
  printf 'DIAG_STAGE=%q\n' "$STAGE"
} > "$SIDE" 2>/dev/null || true

log_line "[retry_agent] stage=$STAGE code=$CODE attempts=$ATTEMPTS model=$MODEL_USED rc=$RC"
[ "$CODE" = "OK" ] && exit 0
exit "$RC"
