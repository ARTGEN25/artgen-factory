#!/usr/bin/env bash
# _shared/senior_agent.sh — three-stage senior engineering agent.
#
#   Stage 1 Architect : writes SPEC.md (stack, tree, start command, port, plan)
#   Stage 2 Builder   : implements every file inside WORK_DIR
#   Stage 3 QA        : build -> serve -> Playwright (desktop + mobile) -> repair
#
# Inputs (env):
#   PROJECT_NAME  required, [A-Za-z0-9_-]
#   TASK_TYPE     web_3d | fullstack | bot   (default web_3d)
#   PROMPT        required, the product brief
#   WORK_DIR      default /tmp/product_work/$PROJECT_NAME
#   MODEL         default opencode/deepseek-v4.1-flash-free
#   PORT          default 3000
#
# Outputs:
#   $WORK_DIR/SPEC.md, source tree, qa artifacts, STATUS (VERIFIED|FAILED)
#   /tmp/${PROJECT_NAME}.tar.gz  (clean source archive, no node_modules/.env/dist)
#
# Exit: 0 only when Stage 3 passed.

set -uo pipefail

PROJECT_NAME="${PROJECT_NAME:-}"
TASK_TYPE="${TASK_TYPE:-web_3d}"
PROMPT="${PROMPT:-}"
PORT="${PORT:-3000}"
MODEL="${MODEL:-opencode/deepseek-v4.1-flash-free}"
# Free/secondary model used when the primary is rate-limited or times out.
FALLBACK_MODEL="${FALLBACK_MODEL:-opencode/deepseek-v4.1-flash-free},google/gemini-3.5-flash-lite"
# Per-stage wall-clock caps: one hung OpenCode call must never eat the job.
# A coding turn is bounded by PROGRESS, not by a stopwatch. Run 48982017722
# killed three productive builder turns at exactly 720s (15 real file edits,
# zero output because the model streams nothing until it flushes) and then
# reported VERIFIED because QA passed on the half-applied tree. So:
#   * BUILDER_TIMEOUT is a generous hard cap,
#   * BUILDER_STALL kills an attempt only after N seconds with NO file change
#     and no output growth (a real hang looks exactly like that),
#   * AGENT_BUDGET keeps the whole agent phase inside the 90-minute job cap.
QA_INSTALL_TIMEOUT="${QA_INSTALL_TIMEOUT:-300}"
QA_BUILD_TIMEOUT="${QA_BUILD_TIMEOUT:-420}"
QA_PLAYWRIGHT_TIMEOUT="${QA_PLAYWRIGHT_TIMEOUT:-300}"
ARCHITECT_TIMEOUT="${ARCHITECT_TIMEOUT:-360}"
BUILDER_TIMEOUT="${BUILDER_TIMEOUT:-1500}"
BUILDER_STALL="${BUILDER_STALL:-480}"
REPAIR_TIMEOUT="${REPAIR_TIMEOUT:-480}"
AGENT_BUDGET="${AGENT_BUDGET:-3900}"
SCRIPT_START_EPOCH="$(date +%s)"
FAIL_CODE="OK"
STAGE_FAILED=""

if [ -z "$PROJECT_NAME" ] || [ -z "$PROMPT" ]; then
  echo "SENIOR_AGENT_ERROR: PROJECT_NAME and PROMPT are required" >&2
  exit 2
fi
if ! printf '%s' "$PROJECT_NAME" | grep -Eq '^[A-Za-z0-9_-]{1,64}$'; then
  echo "SENIOR_AGENT_ERROR: PROJECT_NAME must be 1-64 chars [A-Za-z0-9_-]" >&2
  exit 2
fi

WORK_DIR="${WORK_DIR:-/tmp/product_work/$PROJECT_NAME}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SKILLS_DIR="$REPO_ROOT/.opencode/skills"
OPENCODE_BIN="${HOME}/.opencode/bin/opencode"
BUILD_LOG="$WORK_DIR/build.log"
SERVER_LOG="$WORK_DIR/server.log"

mkdir -p "$WORK_DIR"
: > "$BUILD_LOG"
: > "$SERVER_LOG"

log() { printf '[senior] %s\n' "$*" | tee -a "$BUILD_LOG"; }
hr()  { log "------------------------------------------------------------"; }

# Stakes-aware model tiers + strong-call circuit breaker (Batch B1 Phase 1).
# shellcheck source=_shared/model_tier.sh
. "$REPO_ROOT/_shared/model_tier.sh"

# ---------------------------------------------------------------- skill load
case "$TASK_TYPE" in
  web_3d)    SKILL_NAME="frontend-3d-design"; EXPECT_CANVAS=1 ;;
  fullstack) SKILL_NAME="fullstack-backend";  EXPECT_CANVAS=0 ;;
  bot)       SKILL_NAME="bots-automation";    EXPECT_CANVAS=0 ;;
  *) echo "SENIOR_AGENT_ERROR: task_type must be web_3d | fullstack | bot" >&2; exit 2 ;;
esac

SKILL_FILE="$SKILLS_DIR/$SKILL_NAME/SKILL.md"
QA_FILE="$SKILLS_DIR/qa-verifier/SKILL.md"
for f in "$SKILL_FILE" "$QA_FILE"; do
  [ -f "$f" ] || { echo "SENIOR_AGENT_ERROR: missing skill $f" >&2; exit 2; }
done

SKILL_TEXT="$(cat "$SKILL_FILE")"
QA_TEXT="$(cat "$QA_FILE")"

# ------------------------------------------------ agent memory (read gate)
# Generic lessons are mounted by the workflow (checkout of artgen-memory). The
# gate exists so the agent reads its skills, its memory, and THIS project only.
MEMORY_DIR="${ARTGEN_MEMORY_DIR:-/tmp/artgen_memory}"
MEMORY_FILE="$MEMORY_DIR/learnings/mistakes_fixed.md"
MEMORY_TEXT=""
if [ -f "$MEMORY_FILE" ]; then
  # Batch B2: tag-aware selection (task type + recency) instead of blind
  # head -c 12000, which favored the oldest bytes and ignored relevance.
  MEMORY_TEXT="$(python3 "$REPO_ROOT/_shared/learn_select.py" "$MEMORY_FILE" "$TASK_TYPE" --max-bytes 8000 2>/dev/null || true)"
  [ -n "$MEMORY_TEXT" ] || MEMORY_TEXT="$(head -c 8000 "$MEMORY_FILE" 2>/dev/null || true)"
fi
READ_GATE='READ GATE: stay inside this project directory. The skills above, the memory block above, and this project'"'"'s own CONTEXT.md/SPEC.md are the only sources. Never copy code, copy, or structure from another project.'
if [ -z "$MEMORY_TEXT" ]; then
  log "MEMORY: none mounted (building without past lessons)"
fi

# --------------------------------------------------------------- opencode
ensure_opencode() {
  [ -x "$OPENCODE_BIN" ] && return 0
  local attempt
  for attempt in 1 2 3; do
    log "installing opencode (attempt $attempt/3)"
    if curl -fsSL https://opencode.ai/v2/install | bash; then
      [ -x "$OPENCODE_BIN" ] && return 0
    fi
    sleep $((attempt * 5))
  done
  return 1
}

if ! ensure_opencode; then
  echo "SENIOR_AGENT_ERROR: opencode install failed" >&2
  echo "FAILED" > "$WORK_DIR/STATUS"
  exit 1
fi

[ -d "$WORK_DIR/.git" ] || (cd "$WORK_DIR" && git init -q 2>/dev/null || true)

# ------------------------------------------------------- incremental restore
INCREMENTAL_MODE=0
OC_CFG="/tmp/oc_builder_cfg.json"

# Context7 is a docs MCP: the Architect and Builder can ask it for current
# framework APIs. It is enabled only for those two stages; a rate limit or a
# cold npx start must never fail the build (the prompts say so explicitly).
write_oc_cfg() {
  cat > "$OC_CFG" <<'JSON'
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "context7": {
      "type": "local",
      "command": ["npx", "-y", "@upstash/context7-mcp"],
      "enabled": true,
      "timeout": 10000
    }
  }
}
JSON
  log "context7 MCP config: $OC_CFG"
}

# A previous release in Drive web_builds/<project>.tar.gz is restored in place
# so an upgrade edits the real app instead of generating a new one. Any failure
# (missing archive, network, unsafe tar) silently falls back to a fresh build.
restore_previous_build() {
  local listing
  if [ -z "${APPS_SCRIPT_URL:-}" ] || [ -z "${APPS_SCRIPT_TOKEN:-}" ]; then
    log "INCREMENTAL_RESTORE=NONE project=${PROJECT_NAME} (APPS_SCRIPT_URL/TOKEN not set)"
    return 0
  fi
  listing="$(bash "$REPO_ROOT/_shared/callback.sh" list_assets web_builds "${PROJECT_NAME}.tar.gz" 2>/dev/null || true)"
  if [ -z "$listing" ]; then
    log "INCREMENTAL_RESTORE=NONE project=${PROJECT_NAME} (no Drive listing)"
    return 0
  fi
  if ! printf '%s' "$listing" | python3 -c 'import json, sys
raw = sys.stdin.read().strip()
try:
    files = json.loads(raw)
except Exception:
    sys.exit(1)
name = sys.argv[1]
sys.exit(0 if isinstance(files, list) and any(str((f or {}).get("name")) == name for f in files) else 3)' "${PROJECT_NAME}.tar.gz"; then
    log "INCREMENTAL_RESTORE=NONE project=${PROJECT_NAME}"
    return 0
  fi

  log "incremental: found web_builds/${PROJECT_NAME}.tar.gz"
  if ! bash "$REPO_ROOT/_shared/callback.sh" download_chunked web_builds "${PROJECT_NAME}.tar.gz" /tmp/prev_app.tar.gz >>"$BUILD_LOG" 2>&1; then
    log "INCREMENTAL_RESTORE=FAILED_DOWNLOAD project=${PROJECT_NAME}"
    return 0
  fi
  if ! python3 - /tmp/prev_app.tar.gz "$WORK_DIR" <<'PYEX'
import os, sys, tarfile
tar_path, dest = sys.argv[1], sys.argv[2]
with tarfile.open(tar_path) as tf:
    members = tf.getmembers()
    if not members:
        raise SystemExit("empty archive")
    for m in members:
        norm = os.path.normpath(m.name.replace("\\", "/"))
        if os.path.isabs(norm) or norm == ".." or norm.startswith("../"):
            raise SystemExit("unsafe path: %s" % m.name)
        if m.issym() or m.islnk():
            raise SystemExit("links not allowed: %s" % m.name)
    tf.extractall(dest)
entries = [e for e in os.listdir(dest)
           if not e.startswith(".") and e not in ("build.log", "server.log")]
if len(entries) == 1 and os.path.isdir(os.path.join(dest, entries[0])):
    top = os.path.join(dest, entries[0])
    for name in os.listdir(top):
        os.replace(os.path.join(top, name), os.path.join(dest, name))
    os.rmdir(top)
print("restored entries:", len(entries))
PYEX
  then
    log "INCREMENTAL_RESTORE=FAILED_EXTRACT project=${PROJECT_NAME}"
    return 0
  fi

  INCREMENTAL_MODE=1
  log "INCREMENTAL_RESTORE=OK project=${PROJECT_NAME} files=$(find "$WORK_DIR" -type f -not -name 'build.log' -not -name 'server.log' | wc -l | tr -d ' ')"
}

restore_previous_build

# Batch B2 Phase 4: on incremental restore, generate one static structure map
# for Architect + Builder prompts. It is never packed back into the clean
# source tar (see tar --exclude below) and is not refreshed mid-run.
if [ "$INCREMENTAL_MODE" = "1" ]; then
  python3 "$REPO_ROOT/_shared/structure_map.py" "$WORK_DIR" >>"$BUILD_LOG" 2>&1 || true
  log "$(tail -n 1 "$BUILD_LOG" 2>/dev/null | grep '^STRUCTURE_MAP:' || echo 'STRUCTURE_MAP: not generated')"
fi

# A restored archive contains the PREVIOUS run's QA artifacts and STATUS. If
# they survive, a cancelled/failed build uploads and registers stale VERIFIED
# results (the 48960218826 false positive). Always start QA from zero.
rm -f "$WORK_DIR/qa_report.json" "$WORK_DIR/qa_desktop.png" "$WORK_DIR/qa_mobile.png" "$WORK_DIR/STATUS"
log "stale QA/STATUS cleared (qa_report.json, qa_desktop.png, qa_mobile.png, STATUS)"

# Seconds left before the script must stop and report honestly.
time_left() { echo $(( AGENT_BUDGET - ( $(date +%s) - SCRIPT_START_EPOCH ) )); }

# Progress heartbeat (Batch B2 Phase 3a): structured, throttled milestone.
# Writes stage/step into Task_Queue (no Runs_Log row, no phone notification)
# and is strictly best-effort. Only stage transitions are emitted, never per
# tool call, and never more often than once every 45s.
PROGRESS_STEP_TOTAL="${PROGRESS_STEP_TOTAL:-5}"
PROGRESS_STEP_INDEX="${PROGRESS_STEP_INDEX:-0}"
PROGRESS_STEP_LABEL="${PROGRESS_STEP_LABEL:-}"
PROGRESS_STAGE="${PROGRESS_STAGE:-agent}"
PROGRESS_TIER="${PROGRESS_TIER:-fast}"
PROGRESS_LAST_EPOCH=0
PROGRESS_LAST_KEY=""

progress() {
  local stage="${1:-$PROGRESS_STAGE}" elapsed="${2:-0}" now key step_index step_label tier body
  [ -n "${TASK_ID:-}" ] || return 0
  [ -n "${APPS_SCRIPT_URL:-}" ] || return 0
  now="$(date +%s)"
  key="${PROGRESS_STEP_INDEX}:${PROGRESS_STEP_LABEL}:${stage}"
  if [ -n "$PROGRESS_LAST_KEY" ]; then
    [ "$key" = "$PROGRESS_LAST_KEY" ] && return 0
    if [ $(( now - PROGRESS_LAST_EPOCH )) -lt 45 ]; then
      return 0
    fi
  fi
  PROGRESS_LAST_KEY="$key"
  PROGRESS_LAST_EPOCH="$now"
  [ "${elapsed:-0}" -gt 0 ] 2>/dev/null || elapsed=$(( now - SCRIPT_START_EPOCH ))
  stage="$(printf '%s' "$stage" | tr -cd 'A-Za-z0-9_:.=-' | cut -c1-40)"
  [ -n "$stage" ] || stage="agent"
  step_index="$(printf '%s' "$PROGRESS_STEP_INDEX" | tr -cd '0-9' | cut -c1-3)"
  [ -n "$step_index" ] || step_index=0
  step_label="$(printf '%s' "$PROGRESS_STEP_LABEL" | tr -cd 'A-Za-z0-9_:.=-' | cut -c1-48)"
  tier="$(printf '%s' "$PROGRESS_TIER" | tr -cd 'A-Za-z0-9_-' | cut -c1-16)"
  [ -n "$tier" ] || tier="fast"
  body="$(printf '{"event_type":"TASK_PROGRESS","task_id":"%s","stage":"%s","elapsed_sec":%s,"step_index":%s,"step_total":%s,"step_label":"%s","tier":"%s","project_name":"%s","source":"senior_agent"}' \
    "$(printf '%s' "$TASK_ID" | tr -cd 'A-Za-z0-9._:-')" \
    "$stage" "$elapsed" "$step_index" "$PROGRESS_STEP_TOTAL" "$step_label" "$tier" \
    "$(printf '%s' "$PROJECT_NAME" | tr -cd 'A-Za-z0-9_-')")"
  timeout 25 bash "$REPO_ROOT/_shared/callback.sh" post "$body" >/dev/null 2>&1 || true
}

set_progress_step() {
  # set_progress_step <index> <label> <stage> <tier>
  PROGRESS_STEP_INDEX="$1"
  PROGRESS_STEP_LABEL="$2"
  PROGRESS_STAGE="$3"
  PROGRESS_TIER="${4:-${SELECTED_TIER:-fast}}"
  progress "$PROGRESS_STAGE" 0
}

# run_agent <prompt-file> <stage-label> [1 = load the Context7 docs MCP] [timeout]
# Batch B2: Context7 is enabled for Architect, Builder and Repair #1/#2
# (docs drift is a repair failure mode too); a cold MCP start never fails a build.
run_agent() {
  local prompt_file="$1" label="$2" use_cfg="${3:-0}" want="${4:-$BUILDER_TIMEOUT}" rc
  local side="/tmp/artgen_diag.stage" cfg_args=()
  local left use
  left="$(time_left)"
  use="$want"
  [ "$left" -lt "$use" ] && use="$left"
  if [ "$use" -lt 60 ]; then
    log "STAGE: $label SKIPPED — agent wall-clock budget exhausted (${left}s left)"
    FAIL_CODE="ERR_TIMEOUT"
    python3 "$REPO_ROOT/_shared/diag.py" set --code ERR_TIMEOUT --stage "$label" \
      --model "$MODEL" --attempts 0 --detail "agent wall-clock budget exhausted" \
      >>"$BUILD_LOG" 2>&1 || true
    return 124
  fi
  hr
  log "STAGE: $label (model=$MODEL fallback=$FALLBACK_MODEL timeout=${use}s, stall=${BUILDER_STALL}s, context7=$use_cfg)"
  PROGRESS_TIER="${SELECTED_TIER:-fast}"
  progress "${PROGRESS_STAGE:-agent}" 0
  [ "$use_cfg" = "1" ] && [ -s "$OC_CFG" ] && cfg_args=(--config "$OC_CFG")
  rm -f "$side"
  OPENCODE_BIN="$OPENCODE_BIN" bash "$REPO_ROOT/_shared/retry_agent.sh" \
    --stage "$label" --prompt "$prompt_file" --dir "$WORK_DIR" \
    --timeout "$use" --stall-timeout "$BUILDER_STALL" --model "$MODEL" --fallback "$FALLBACK_MODEL" \
    --log "$BUILD_LOG" --side "$side" "${cfg_args[@]}"
  rc=$?
  if [ -s "$side" ]; then
    # shellcheck disable=SC1090
    . "$side"
    log "stage '$label' exit=$rc code=${DIAG_CODE:-ERR_UNKNOWN} attempts=${DIAG_ATTEMPTS:-1} model=${DIAG_MODEL:-$MODEL}"
    [ "$rc" -ne 0 ] && [ "${DIAG_CODE:-}" != "OK" ] && FAIL_CODE="${DIAG_CODE:-ERR_UNKNOWN}"
  else
    log "stage '$label' exit=$rc (no diag side file)"
    [ "$rc" -ne 0 ] && FAIL_CODE="ERR_UNKNOWN"
  fi
  # A stage that did not finish its turn is remembered forever: the final
  # verdict must never say VERIFIED just because the leftover tree still
  # builds. That is exactly the 48982017722 / 48975698007 false positive.
  if [ "$rc" -ne 0 ]; then
    STAGE_FAILED="${STAGE_FAILED} ${label}"
  fi
  return "$rc"
}

# --------------------------------------------------------------- Stage 1
# Prompt files are built with printf (never an unquoted heredoc): skill text
# contains backticks and $ that a heredoc would execute as shell.
write_stage1_prompt() {
  {
    echo "You are the ARCHITECT in a three-stage senior engineering pipeline."
    echo
    echo "PRODUCT BRIEF:"
    printf '%s\n\n' "$PROMPT"
    printf 'TASK TYPE: %s\n\n' "$TASK_TYPE"
    printf '=== SKILL: %s ===\n%s\n\n' "$SKILL_NAME" "$SKILL_TEXT"
    printf '=== SKILL: qa-verifier ===\n%s\n\n' "$QA_TEXT"
    if [ -n "$MEMORY_TEXT" ]; then
      printf '=== AGENT MEMORY: generic lessons, never repeat them ===\n%s\n\n' "$MEMORY_TEXT"
    fi
    if [ -f "$WORK_DIR/STRUCTURE_MAP.md" ]; then
      printf '=== STATIC STRUCTURE MAP (incremental project, read-only snapshot) ===\n%s\n\n' "$(cat "$WORK_DIR/STRUCTURE_MAP.md")"
    fi
    printf '%s\n\n' "$READ_GATE"
    cat <<'STATIC'
YOUR ONLY JOB RIGHT NOW: write a short, concrete SPEC.md in the current
directory (the project root). Do not create source files yet.

SPEC.md must contain exactly these sections:
1. Overview - one paragraph, what the product is and who uses it.
2. Stack - exact packages/versions strategy (must install offline from
   npm/pip registries; no CDN <script> tags).
3. File tree - every file you will create, with one-line purpose.
4. Start command - the exact command that serves the app, and the port
   (see TASK TYPE/PORT in the brief), bound to 127.0.0.1.
5. Verification plan - build command, test command, and what the Playwright
   desktop+mobile checks must prove.
6. Risks - the two most likely failure modes and how the plan avoids them.

Keep SPEC.md under 120 lines. Write it, then stop.
STATIC
    if [ "$INCREMENTAL_MODE" = "1" ]; then
      cat <<'INCR'

INCREMENTAL UPGRADE MODE: an earlier release of this project was restored into
this directory. Read CONTEXT.md (if present) and inspect the existing files and
artgen.run.json before deciding anything. Then write UPDATE_PLAN.md (under 80
lines) with: (a) what already exists and must stay exactly as it is (name,
visual identity, copy, layout, features), (b) the smallest targeted additions
that satisfy the PRODUCT BRIEF, (c) the files each addition touches, (d) how the
existing QA gate still proves the app works. Refresh SPEC.md in place so it
describes the upgraded product. Never plan a from-scratch rewrite.

Use the Context7 MCP server if you need current API docs for a dependency
already in the project. If Context7 is unavailable or times out, proceed with
your own knowledge and do not treat it as a failure.
INCR
    fi
  } > "$WORK_DIR/.prompt_stage1.txt"
}

write_stage2_prompt() {
  {
    echo "You are the BUILDER in a three-stage senior engineering pipeline."
    echo "The ARCHITECT has written SPEC.md in this directory; read it first."
    echo
    echo "PRODUCT BRIEF:"
    printf '%s\n\n' "$PROMPT"
    printf 'TASK TYPE: %s\n\n' "$TASK_TYPE"
    printf '=== SKILL: %s ===\n%s\n\n' "$SKILL_NAME" "$SKILL_TEXT"
    printf '=== SKILL: qa-verifier ===\n%s\n\n' "$QA_TEXT"
    if [ -n "$MEMORY_TEXT" ]; then
      printf '=== AGENT MEMORY: generic lessons, never repeat them ===\n%s\n\n' "$MEMORY_TEXT"
    fi
    if [ -f "$WORK_DIR/STRUCTURE_MAP.md" ]; then
      printf '=== STATIC STRUCTURE MAP (incremental project, read-only snapshot) ===\n%s\n\n' "$(cat "$WORK_DIR/STRUCTURE_MAP.md")"
    fi
    printf '%s\n\n' "$READ_GATE"
    cat <<'STATIC'
YOUR JOB: implement the complete product in the current directory, matching
SPEC.md. Requirements:

- Create every file listed in SPEC.md. Real, working code - no placeholders,
  no TODOs, no "coming soon" panels.
- Dependencies must come from package.json / requirements.txt only. Never use
  a CDN <script> or a remote font stylesheet; the runner may be offline for
  third-party hosts.
- The app must serve on 127.0.0.1:3000 with the start command from SPEC.md.
- Do NOT run a long-lived server yourself; do not run "npm run dev" and wait.
  You may run installs and one-off build/typecheck commands.
- Do not delete or edit SPEC.md.
- Write `artgen.run.json` in the project root so Auto-Preview can boot the
  project without guessing:
    {"install":"npm install --no-audit --no-fund",
     "build":"npm run build",
     "start":"npm run dev -- --host 0.0.0.0 --port 3000",
     "port":3000,"serve":"static"}
  `build` may be "" when there is nothing to build, and `serve` is "static"
  when the build output (dist/) is what a preview should serve.
- If you use Vite, also set `server: { allowedHosts: true }` and
  `preview: { allowedHosts: true }` in vite.config.js so a tunnel host works.

When finished, stop. Stage 3 will install, build, serve and verify your work.
STATIC
    echo
    echo "REQUIRED WORK LOOP: write files -> run -> inspect failures -> fix -> re-check"
    echo "Run this bounded local checker from the project directory (no server):"
    printf '  bash "%s/_shared/local_check.sh" "%s" "%s"\n' \
      "$REPO_ROOT" "$WORK_DIR" "$TASK_TYPE"
    echo "Inspect the printed last-60-lines failure summary, fix the root cause, and"
    echo "re-run until it prints LOCAL_CHECK_OK and exits 0 before you finish."
    echo "Reminder: never leave a background server or watch process running."
    if [ "$INCREMENTAL_MODE" = "1" ]; then
      cat <<'INCR'

INCREMENTAL UPGRADE MODE: this directory already contains a working app that
was restored from Drive, and UPDATE_PLAN.md describes the delta. Implement ONLY
that delta:
- Do not rewrite, rename, restyle or reformat files that already work.
- Preserve the app name, title, existing features, layout and copy unless the
  brief explicitly changes them.
- Add new files only for new features; edit existing files surgically.
- Keep artgen.run.json valid and update it only if the start/build commands
  actually change.
- If a dependency is needed, add it to package.json rather than a CDN tag.
- Delete nothing the user did not ask to remove.

Use the Context7 MCP server for current API docs when the change depends on a
library version. If it is rate-limited or unavailable, proceed without it and
do not fail the build.
INCR
    fi
  } > "$WORK_DIR/.prompt_stage2.txt"
}

write_repair_prompt() {
  local failures="$1"
  {
    echo "You are the BUILDER in repair mode. Stage 3 QA failed on this project."
    echo
    printf 'TASK TYPE: %s\n\n' "$TASK_TYPE"
    printf '=== SKILL: %s ===\n%s\n\n' "$SKILL_NAME" "$SKILL_TEXT"
    printf '=== SKILL: qa-verifier ===\n%s\n\n' "$QA_TEXT"
    if [ -n "$MEMORY_TEXT" ]; then
      printf '=== AGENT MEMORY: generic lessons, never repeat them ===\n%s\n\n' "$MEMORY_TEXT"
    fi
    printf '%s\n\n' "$READ_GATE"
    echo "EXACT FAILURE OUTPUT (build / server / Playwright):"
    printf '%s\n\n' "$failures"
    cat <<'STATIC'
YOUR JOB: fix the root cause in the current directory, then stop.
Rules:
- Change the minimum necessary. Do not rewrite the app from scratch.
- Never satisfy a check by hiding errors, deleting the canvas, removing text,
  or replacing the app with a placeholder page.
- Keep the start command and port from SPEC.md working.
- You may run installs, builds and one-off checks. Do not leave a server
  running.
STATIC
  } > "$WORK_DIR/.prompt_repair.txt"
}

hr
log "PROJECT=$PROJECT_NAME TYPE=$TASK_TYPE WORK_DIR=$WORK_DIR SKILL=$SKILL_NAME"

# --------------------------------------------------------------- Stage 1
write_oc_cfg
select_stage_model architect
MODEL="$SELECTED_MODEL"
FALLBACK_MODEL="$SELECTED_FALLBACK"
PROGRESS_STEP_INDEX=1
PROGRESS_STEP_LABEL="architect"
PROGRESS_STAGE="architect"
PROGRESS_TIER="$SELECTED_TIER"
SPEC_OK=0
for attempt in 1 2; do
  write_stage1_prompt
  run_agent "$WORK_DIR/.prompt_stage1.txt" "architect (attempt $attempt)" 1 "$ARCHITECT_TIMEOUT"
  if [ -s "$WORK_DIR/SPEC.md" ] && [ "$(wc -c < "$WORK_DIR/SPEC.md")" -gt 200 ]; then
    SPEC_OK=1
    break
  fi
  log "SPEC.md missing or too short; retrying architect"
done
if [ "$SPEC_OK" -ne 1 ]; then
  log "ARCHITECT FAILED: no usable SPEC.md"
  echo "FAILED" > "$WORK_DIR/STATUS"
  exit 1
fi
log "SPEC.md ok ($(wc -c < "$WORK_DIR/SPEC.md") bytes)"

# --------------------------------------------------------------- Stage 2
# ---------------------------------------------------- preview contract
# A project without artgen.run.json cannot be previewed deterministically, so
# one is synthesised from the detected stack. The file is never overwritten.
ensure_preview_contract() {
  [ -s "$WORK_DIR/artgen.run.json" ] && return 0
  PORT="$PORT" python3 - "$WORK_DIR" <<'PYGEN' || return 0
import json, os, sys

root = sys.argv[1]
port = int(os.environ.get("PORT") or 3000)
spec = {"install": "", "build": "", "start": "", "port": port}

pkg = os.path.join(root, "package.json")
if os.path.isfile(pkg):
    try:
        data = json.load(open(pkg))
    except Exception:
        data = {}
    scripts = data.get("scripts") or {}
    spec["install"] = "npm install --no-audit --no-fund"
    if scripts.get("build"):
        spec["build"] = "npm run build"
        spec["serve"] = "static"
    if scripts.get("start"):
        spec["start"] = "npm start"
    elif scripts.get("dev"):
        spec["start"] = "npm run dev -- --host 0.0.0.0 --port %d" % port
    else:
        for cand in ("dist", "build", "out"):
            if os.path.isfile(os.path.join(root, cand, "index.html")):
                spec["start"] = "python3 -m http.server %d --bind 0.0.0.0 --directory %s" % (port, cand)
                break
elif os.path.isfile(os.path.join(root, "requirements.txt")) or any(
        os.path.isfile(os.path.join(root, n)) for n in ("app.py", "main.py", "server.py")):
    if os.path.isfile(os.path.join(root, "requirements.txt")):
        spec["install"] = "python3 -m pip install -r requirements.txt"
    for name in ("app.py", "main.py", "server.py"):
        if os.path.isfile(os.path.join(root, name)):
            spec["start"] = "python3 %s" % name
            break
elif os.path.isfile(os.path.join(root, "index.html")):
    spec["start"] = "python3 -m http.server %d --bind 0.0.0.0" % port

if not spec["start"]:
    spec["start"] = "python3 -m http.server %d --bind 0.0.0.0" % port

with open(os.path.join(root, "artgen.run.json"), "w") as fh:
    json.dump(spec, fh, indent=2)
    fh.write("\n")
print("artgen.run.json synthesised")
PYGEN
  return 0
}

select_stage_model builder
MODEL="$SELECTED_MODEL"
FALLBACK_MODEL="$SELECTED_FALLBACK"
PROGRESS_STEP_INDEX=2
PROGRESS_STEP_LABEL="builder"
PROGRESS_STAGE="builder"
PROGRESS_TIER="$SELECTED_TIER"
write_stage2_prompt
run_agent "$WORK_DIR/.prompt_stage2.txt" "builder" 1 "$BUILDER_TIMEOUT"
ensure_preview_contract
log "preview contract: $(tr -d '\n' < "$WORK_DIR/artgen.run.json" 2>/dev/null | cut -c1-160)"

# --------------------------------------------------------- Stage 3 helpers
server_pid=""

stop_server() {
  [ -n "$server_pid" ] || return 0
  kill -TERM "-$server_pid" 2>/dev/null || kill -TERM "$server_pid" 2>/dev/null || true
  sleep 2
  kill -KILL "-$server_pid" 2>/dev/null || kill -KILL "$server_pid" 2>/dev/null || true
  # Vite/esbuild children can outlive the group on some runners.
  pkill -f "vite.*--port $PORT" 2>/dev/null || true
  server_pid=""
}
trap 'stop_server' EXIT

http_code() {
  curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:$PORT$1" 2>/dev/null || true
}

wait_http() {
  local i code
  for i in $(seq 1 45); do
    code="$(http_code /)"
    [ "$code" = "200" ] && return 0
    code="$(http_code /health)"
    [ "$code" = "200" ] && return 0
    sleep 1
  done
  return 1
}

start_candidate() {
  local cmd="$1"
  stop_server
  (
    cd "$WORK_DIR" || exit 1
    setsid bash -c "$cmd" >"$SERVER_LOG" 2>&1 &
    echo $! > "$WORK_DIR/.server.pid"
  )
  server_pid="$(cat "$WORK_DIR/.server.pid" 2>/dev/null || true)"
  [ -n "$server_pid" ] || return 1
  wait_http
}

install_and_build() {
  local rc=0
  hr
  if [ -f "$WORK_DIR/package.json" ]; then
    log "npm install (cap ${QA_INSTALL_TIMEOUT}s)"
    ( cd "$WORK_DIR" && timeout "$QA_INSTALL_TIMEOUT" npm install --no-audit --no-fund ) 2>&1 | tee -a "$BUILD_LOG"
    rc=${PIPESTATUS[0]}
    [ "$rc" -eq 0 ] || { log "npm install failed ($rc)"; return 1; }

    if node -e "const p=require('$WORK_DIR/package.json');process.exit(p.scripts&&p.scripts.build?0:1)" 2>/dev/null; then
      log "npm run build (cap ${QA_BUILD_TIMEOUT}s)"
      ( cd "$WORK_DIR" && timeout "$QA_BUILD_TIMEOUT" npm run build ) 2>&1 | tee -a "$BUILD_LOG"
      rc=${PIPESTATUS[0]}
      [ "$rc" -eq 0 ] || { log "npm run build failed ($rc)"; return 1; }
    else
      log "no build script; skipping npm run build"
    fi

    if [ -f "$WORK_DIR/tsconfig.json" ]; then
      log "tsc --noEmit (cap 240s)"
      ( cd "$WORK_DIR" && timeout 240 npx --no-install tsc --noEmit ) 2>&1 | tee -a "$BUILD_LOG"
      rc=${PIPESTATUS[0]}
      [ "$rc" -eq 0 ] || { log "tsc failed ($rc)"; return 1; }
    fi
  elif [ -f "$WORK_DIR/requirements.txt" ]; then
    log "pip install -r requirements.txt (cap ${QA_INSTALL_TIMEOUT}s)"
    ( cd "$WORK_DIR" && timeout "$QA_INSTALL_TIMEOUT" python3 -m pip install --quiet -r requirements.txt ) 2>&1 | tee -a "$BUILD_LOG"
    rc=${PIPESTATUS[0]}
    [ "$rc" -eq 0 ] || { log "pip install failed ($rc)"; return 1; }
  fi

  if ls "$WORK_DIR"/*.py >/dev/null 2>&1 || [ -d "$WORK_DIR/app" ] || [ -d "$WORK_DIR/src" ]; then
    log "python compileall"
    ( cd "$WORK_DIR" && python3 -m compileall -q . ) 2>&1 | tee -a "$BUILD_LOG"
    rc=${PIPESTATUS[0]}
    [ "$rc" -eq 0 ] || { log "compileall failed ($rc)"; return 1; }
  fi

  if [ -d "$WORK_DIR/tests" ] && { [ -f "$WORK_DIR/requirements.txt" ] || [ -f "$WORK_DIR/pyproject.toml" ]; }; then
    log "pytest"
    ( cd "$WORK_DIR" && python3 -m pytest -q 2>&1 | tail -40 ) | tee -a "$BUILD_LOG"
    rc=${PIPESTATUS[0]}
    [ "$rc" -eq 0 ] || { log "pytest failed ($rc)"; return 1; }
  fi
  [ "$rc" -eq 0 ] || return 1
  log "static gate ok"
  return 0
}

serve_and_verify() {
  local cmd

  if [ "$TASK_TYPE" = "bot" ]; then
    hr
    log "bot: no server/Playwright; validating the CLI"
    local entry=""
    for cand in cli.py main.py bot.py tool/__main__.py; do
      [ -f "$WORK_DIR/$cand" ] && { entry="$cand"; break; }
    done
    if [ -z "$entry" ]; then
      log "no python entrypoint found for bot"
      return 1
    fi
    ( cd "$WORK_DIR" && timeout 60 python3 "$entry" --help ) 2>&1 | tee -a "$BUILD_LOG"
    [ "${PIPESTATUS[0]}" -eq 0 ] || { log "CLI --help failed"; return 1; }
    cp "$BUILD_LOG" "$WORK_DIR/qa_report.json" 2>/dev/null || true
    echo '{"ok":true,"mode":"bot","note":"CLI --help passed; Playwright not applicable"}' > "$WORK_DIR/qa_report.json"
    return 0
  fi

  local candidates=()
  if [ -f "$WORK_DIR/package.json" ]; then
    candidates+=("npm run dev -- --host 127.0.0.1 --port $PORT")
    candidates+=("PORT=$PORT npm start")
    candidates+=("npx --no-install vite preview --host 127.0.0.1 --port $PORT")
  fi
  candidates+=("python3 -m uvicorn app.main:app --host 127.0.0.1 --port $PORT")
  candidates+=("python3 -m uvicorn main:app --host 127.0.0.1 --port $PORT")
  candidates+=("PORT=$PORT python3 app.py")
  candidates+=("PORT=$PORT python3 main.py")
  candidates+=("python3 -m http.server $PORT --bind 127.0.0.1")

  local started=0
  for cmd in "${candidates[@]}"; do
    hr
    log "trying start: $cmd"
    if start_candidate "$cmd"; then
      started=1
      log "server up on 127.0.0.1:$PORT ($cmd)"
      break
    fi
    log "no HTTP 200 from: $cmd"
    if [ -s "$SERVER_LOG" ]; then
      log "server.log tail:"; tail -20 "$SERVER_LOG" | tee -a "$BUILD_LOG"
    fi
  done

  if [ "$started" -ne 1 ]; then
    log "NO SERVER: every start command failed"
    return 1
  fi

  local qa_args=(--url "http://127.0.0.1:$PORT" --out-dir "$WORK_DIR")
  # QA is run from the repo so the shared script path is stable.
  local qa_script="$REPO_ROOT/_shared/qa_verify.py"
  [ "$EXPECT_CANVAS" = "1" ] && qa_args+=(--expect-canvas)

  hr
  log "Playwright QA: ${qa_args[*]}"
  ( cd "$REPO_ROOT" && timeout "$QA_PLAYWRIGHT_TIMEOUT" python3 "$qa_script" "${qa_args[@]}" ) 2>&1 | tee -a "$BUILD_LOG"
  local qa_rc=${PIPESTATUS[0]}
  # rc 124 means the wall clock killed Playwright, not a WebGL assertion.
  stop_server
  if [ "$qa_rc" -ne 0 ]; then
    log "Playwright QA FAILED ($qa_rc)"
    return 1
  fi
  log "Playwright QA passed (desktop + mobile)"
  return 0
}

verify_once() {
  install_and_build || return 1
  serve_and_verify || return 1
  return 0
}

collect_failures() {
  # The exact errors handed back to the builder: build tail + server + QA report.
  {
    echo "--- build.log (tail) ---"
    tail -80 "$BUILD_LOG" 2>/dev/null
    echo "--- server.log (tail) ---"
    tail -40 "$SERVER_LOG" 2>/dev/null
    if [ -f "$WORK_DIR/qa_report.json" ]; then
      echo "--- qa_report.json (trimmed) ---"
      python3 - "$WORK_DIR/qa_report.json" <<'PY' 2>/dev/null || head -c 4000 "$WORK_DIR/qa_report.json"
import json, sys
d = json.load(open(sys.argv[1]))
out = {"ok": d.get("ok"), "errors": d.get("errors", [])[:10]}
for key in ("desktop", "mobile"):
    v = d.get(key) or {}
    out[key] = {
        "ok": v.get("ok"),
        "http_status": v.get("http_status"),
        "console_errors": v.get("console_errors", [])[:5],
        "page_errors": v.get("page_errors", [])[:5],
        "text_length": v.get("text_length"),
        "canvas": v.get("canvas"),
        "errors": v.get("errors", [])[:5],
    }
print(json.dumps(out, indent=1)[:6000])
PY
    fi
  } 2>/dev/null
}

# ------------------------------------------------- Stage 3: verify + repair
VERIFIED=0
for attempt in 0 1 2; do
  if [ "$attempt" -gt 0 ]; then
    hr
    log "REPAIR ITERATION $attempt/2"
    failures="$(collect_failures)"
    # Self-improving loop: one generic, deduped lesson per repair shape.
    python3 "$REPO_ROOT/_shared/learn.py" --qa-report "$WORK_DIR/qa_report.json" --build-log "$BUILD_LOG" --task-type "$TASK_TYPE" --code "$FAIL_CODE" --stage "repair $attempt" --out /tmp/artgen_lessons.md >>"$BUILD_LOG" 2>&1 || true
    if [ "$attempt" -eq 1 ]; then
      select_stage_model repair_1
      PROGRESS_STEP_INDEX=4
      PROGRESS_STEP_LABEL="repair_1"
    else
      select_stage_model repair_final
      PROGRESS_STEP_INDEX=5
      PROGRESS_STEP_LABEL="repair_2"
    fi
    MODEL="$SELECTED_MODEL"
    FALLBACK_MODEL="$SELECTED_FALLBACK"
    PROGRESS_STAGE="repair"
    PROGRESS_TIER="$SELECTED_TIER"
    write_repair_prompt "$failures"
    run_agent "$WORK_DIR/.prompt_repair.txt" "repair $attempt" 1 "$REPAIR_TIMEOUT"
    ensure_preview_contract
  fi

  hr
  PROGRESS_STEP_INDEX=3
  PROGRESS_STEP_LABEL="verify"
  PROGRESS_STAGE="verify"
  PROGRESS_TIER="${SELECTED_TIER:-fast}"
  log "VERIFY (attempt $((attempt + 1))/3)"
  progress "verify" 0
  if verify_once; then
    VERIFIED=1
    break
  fi
  log "verification failed on attempt $((attempt + 1))"
done

# ------------------------------------------------------------------ outputs
hr
# Verdict ladder. QA passing on the leftover tree is NOT a verified build when
# a stage was killed mid-turn: run 48982017722 lost three builder turns to
# timeouts, yet the half-applied tree still served a canvas, so the old code
# wrote VERIFIED and reset FAIL_CODE to OK. A partial build is now reported as
# PARTIAL with the real failure code, and it stays a non-success in the ledger.
VERDICT="FAILED"
if [ "$VERIFIED" -eq 1 ]; then
  if [ -z "$STAGE_FAILED" ]; then
    VERDICT="VERIFIED"
  else
    VERDICT="PARTIAL"
    if [ "$FAIL_CODE" = "OK" ]; then FAIL_CODE="ERR_AGENT"; fi
    log "PARTIAL: QA passed but stage(s) never finished:$STAGE_FAILED (code=$FAIL_CODE)"
    python3 "$REPO_ROOT/_shared/diag.py" set --code "$FAIL_CODE" --stage "verify" \
      --model "$MODEL" --attempts 0 \
      --detail "QA passed on a tree whose stage(s) timed out:$STAGE_FAILED" >>"$BUILD_LOG" 2>&1 || true
  fi
fi

echo "$VERDICT" > "$WORK_DIR/STATUS"
if [ "$VERDICT" = "FAILED" ]; then
  # If the agent stages succeeded but verification never did, this is a QA
  # failure, not an agent failure: tag it so the ledger says which.
  if [ "$FAIL_CODE" = "OK" ]; then FAIL_CODE="ERR_QA"; fi
  python3 "$REPO_ROOT/_shared/diag.py" set --code "$FAIL_CODE" --stage "verify" \
    --model "$MODEL" --attempts 0 \
    --detail "stage 3 did not pass after 2 repairs" >>"$BUILD_LOG" 2>&1 || true
  if [ ! -f "$WORK_DIR/qa_report.json" ]; then
    python3 - "$WORK_DIR/qa_report.json" <<'PY' 2>/dev/null || true
import json, sys
json.dump({"ok": False, "errors": ["stage 3 failed after 2 repair iterations"]},
          open(sys.argv[1], "w"), indent=2)
PY
  fi
fi

# Project memory is written only for a verified build and always before the
# archive is packed, so the next incremental run can read it from Drive.
if [ "$VERDICT" = "VERIFIED" ]; then
  FAIL_CODE="OK"
  python3 "$REPO_ROOT/_shared/diag.py" ok --stage "verify" --model "$MODEL" \
    --attempts 0 --detail "Playwright QA passed" >>"$BUILD_LOG" 2>&1 || true
fi
if [ "$VERDICT" != "FAILED" ]; then
  python3 "$REPO_ROOT/_shared/context_md.py" "$WORK_DIR" "$PROJECT_NAME" "$TASK_TYPE" "$PROMPT" "$INCREMENTAL_MODE" >>"$BUILD_LOG" 2>&1 \
    || log "WARN: CONTEXT.md writer failed"
  log "CONTEXT.md: $(wc -c < "$WORK_DIR/CONTEXT.md" 2>/dev/null || echo 0) bytes"
fi

ARCHIVE="/tmp/${PROJECT_NAME}.tar.gz"
rm -f "$ARCHIVE"
tar \
  --exclude='node_modules' \
  --exclude='.venv' \
  --exclude='.git' \
  --exclude='.env' \
  --exclude='.env.*' \
  --exclude='dist' \
  --exclude='*.log' \
  --exclude='.server.pid' \
  --exclude='.prompt_*' \
  --exclude='STRUCTURE_MAP.md' \
  --exclude='STATUS' \
  -czf "$ARCHIVE" -C "$(dirname "$WORK_DIR")" "$(basename "$WORK_DIR")" 2>>"$BUILD_LOG" || true

if [ -s "$ARCHIVE" ]; then
  log "archive: $ARCHIVE ($(wc -c < "$ARCHIVE") bytes)"
else
  log "archive failed"
fi

log "PRODUCT_STATUS=$(cat "$WORK_DIR/STATUS") DIAG_CODE=$FAIL_CODE"
log "QA_REPORT=$WORK_DIR/qa_report.json"
echo "PRODUCT_STATUS=$(cat "$WORK_DIR/STATUS")"
echo "PRODUCT_DIAG_CODE=$FAIL_CODE"
echo "PRODUCT_DIR=$WORK_DIR"
echo "PRODUCT_ARCHIVE=$ARCHIVE"

[ "$VERDICT" = "FAILED" ] && exit 1
exit 0
