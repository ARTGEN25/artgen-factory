#!/usr/bin/env bash
# _shared/android_build.sh — Android APK factory (two modes).
#
#   TASK_TYPE=web_to_apk  PROMPT=<source project slug>
#     Pull web_builds/<source>.tar.gz from Drive, build the web app, copy the
#     built assets into app/src/main/assets/www, then assembleDebug. The APK
#     runs the site offline inside a WebViewAssetLoader origin.
#
#   TASK_TYPE=android_apk PROMPT=<native app brief>
#     Copy _shared/android_template/base into WORK_DIR and let the three-stage
#     agent (architect -> builder -> QA/repair x2) implement the native Kotlin
#     app, then run testDebugUnitTest assembleDebug.
#
# Outputs
#   /tmp/${PROJECT_NAME}.apk        (installable debug APK, validated)
#   $WORK_DIR/STATUS                VERIFIED | FAILED
#   $WORK_DIR/android_build.log     full log
#
# Exit: 0 only when the APK was built and validated.

set -uo pipefail

PROJECT_NAME="${PROJECT_NAME:-}"
TASK_TYPE="${TASK_TYPE:-android_apk}"
PROMPT="${PROMPT:-}"
SOURCE_PROJECT="${SOURCE_PROJECT:-}"
MODEL="${MODEL:-opencode/deepseek-v4.1-flash-free}"
FALLBACK_MODEL="${FALLBACK_MODEL:-opencode/deepseek-v4.1-flash-free},google/gemini-3.5-flash-lite"
STAGE_TIMEOUT="${STAGE_TIMEOUT:-900}"
FAIL_CODE="OK"
WORK_DIR="${WORK_DIR:-/tmp/product_work/$PROJECT_NAME}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE="$REPO_ROOT/_shared/android_template/base"
SKILLS_DIR="$REPO_ROOT/.opencode/skills"

# Generic agent memory (mounted by the workflow) + strict read gate.
MEMORY_DIR="${ARTGEN_MEMORY_DIR:-/tmp/artgen_memory}"
MEMORY_FILE="$MEMORY_DIR/learnings/mistakes_fixed.md"
MEMORY_TEXT=""
if [ -f "$MEMORY_FILE" ]; then
  MEMORY_TEXT="$(python3 "$REPO_ROOT/_shared/learn_select.py" "$MEMORY_FILE" "$TASK_TYPE" --max-bytes 8000 2>/dev/null || true)"
  [ -n "$MEMORY_TEXT" ] || MEMORY_TEXT="$(head -c 8000 "$MEMORY_FILE" 2>/dev/null || true)"
fi
READ_GATE='READ GATE: stay inside this project directory. The skills above, the memory block above, and this project'"'"'s own CONTEXT.md/SPEC.md are the only sources. Never copy code or structure from another project.'

OPENCODE_BIN="${HOME}/.opencode/bin/opencode"
BUILD_LOG="/tmp/${PROJECT_NAME}_android_build.log"
APK_OUT="/tmp/${PROJECT_NAME}.apk"

log() { printf '[android] %s\n' "$*" | tee -a "$BUILD_LOG"; }

fail() {
  printf '[android] ERROR: %s\n' "$*" | tee -a "$BUILD_LOG" >&2
  echo "FAILED" > "$WORK_DIR/STATUS" 2>/dev/null || true
  # One machine-readable code for the ledger: the agent stage that failed if we
  # know it, otherwise the Gradle/QA gate.
  if [ "$FAIL_CODE" = "OK" ]; then FAIL_CODE="ERR_BUILD"; fi
  python3 "$REPO_ROOT/_shared/diag.py" set --code "$FAIL_CODE" --stage "gradle" \
    --model "$MODEL" --attempts 0 --detail "$*" >>"$BUILD_LOG" 2>&1 || true
  echo "ANDROID_DIAG_CODE=$FAIL_CODE" | tee -a "$BUILD_LOG" >&2
  if [ -s "$BUILD_LOG" ]; then
    echo "--- android_build.log (tail 60) ---" >&2
    tail -60 "$BUILD_LOG" >&2
  fi
  exit 1
}

# Strict source project resolution for web_to_apk. Precedence:
#   1) explicit SOURCE_PROJECT workflow input
#   2) structured SOURCE_PROJECT: / EXISTING WEB PROJECT: line in PROMPT
#   3) PROJECT_NAME with a trailing -apk suffix removed
# Prose tokens are never guessed.
source_project() {
  local src="$SOURCE_PROJECT"
  if [ -z "$src" ]; then
    src="$(printf '%s\n' "$PROMPT" | tr -d '\r' | \
      grep -oiE '(^|[^a-z0-9_])(SOURCE_PROJECT|EXISTING WEB PROJECT)[[:space:]]*:[[:space:]]*[A-Za-z0-9_-]+' | \
      head -1 | sed -E 's/.*:[[:space:]]*//' || true)"
  fi
  if [ -z "$src" ]; then
    case "$PROJECT_NAME" in
      *-apk) src="${PROJECT_NAME%-apk}" ;;
      *) src="" ;;
    esac
  fi
  printf '%s' "$src" | tr 'A-Z' 'a-z'
}

# Resolve + validate the web_to_apk source contract; prints the slug on success.
resolve_web_source() {
  local src target
  src="$(source_project)"
  if ! printf '%s' "$src" | grep -Eq '^[a-z0-9][a-z0-9-]{1,62}$'; then
    printf "web_to_apk needs a valid source project slug (got '%s')" "$src"
    return 1
  fi
  target="$(printf '%s' "$PROJECT_NAME" | tr 'A-Z' 'a-z')"
  if [ "$src" = "$target" ]; then
    printf "web_to_apk NAME (%s) must differ from SOURCE (%s); use %s-apk" \
      "$PROJECT_NAME" "$src" "$src"
    return 1
  fi
  printf '%s' "$src"
}

# Download the source archive; any failure is an ERR_DRIVE (never ERR_BUILD).
fetch_web_archive() {
  local src="$1" tar="$2"
  if ! bash "$REPO_ROOT/_shared/callback.sh" download_chunked web_builds "${src}.tar.gz" "$tar" \
      2>&1 | tee -a "$BUILD_LOG"; then
    FAIL_CODE="ERR_DRIVE"
    fail "could not download web_builds/${src}.tar.gz"
  fi
}

# Test hook: let deterministic tests source the resolver helpers without
# touching the Android SDK, template or filesystem.
if [ "${ANDROID_BUILD_LIB_ONLY:-}" = "1" ]; then
  return 0 2>/dev/null || exit 0
fi

case "$TASK_TYPE" in
  android_apk|web_to_apk) ;;
  *) echo "android_build: TASK_TYPE must be android_apk or web_to_apk" >&2; exit 2 ;;
esac
[ -n "$PROJECT_NAME" ] || { echo "android_build: PROJECT_NAME is required" >&2; exit 2; }
printf '%s' "$PROJECT_NAME" | grep -Eq '^[A-Za-z0-9_-]{1,64}$' \
  || { echo "android_build: PROJECT_NAME must be [A-Za-z0-9_-]{1,64}" >&2; exit 2; }
[ -d "$TEMPLATE" ] || { echo "android_build: template missing at $TEMPLATE" >&2; exit 2; }

mkdir -p "$WORK_DIR"
: > "$BUILD_LOG"
echo "RUNNING" > "$WORK_DIR/STATUS"

# --------------------------------------------------------------- android sdk
SDK="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-/usr/local/lib/android/sdk}}"

ensure_android_sdk() {
  [ -d "$SDK" ] || fail "Android SDK not found (ANDROID_HOME=$SDK)"
  export ANDROID_HOME="$SDK"
  export ANDROID_SDK_ROOT="$SDK"

  local sm="$SDK/cmdline-tools/latest/bin/sdkmanager"
  if [ -x "$sm" ]; then
    yes | "$sm" --licenses >/dev/null 2>&1 || true
    local need=()
    [ -d "$SDK/platforms/android-34" ] || need+=("platforms;android-34")
    [ -d "$SDK/build-tools/34.0.0" ] || need+=("build-tools;34.0.0")
    if [ "${#need[@]}" -gt 0 ]; then
      log "installing SDK packages: ${need[*]}"
      yes | "$sm" "${need[@]}" >/dev/null 2>&1 || log "WARN: sdkmanager install failed; continuing"
    fi
  else
    log "WARN: sdkmanager not found at $sm"
  fi

  [ -d "$SDK/platforms/android-34" ] || fail "platforms;android-34 missing in $SDK"
  [ -d "$SDK/build-tools/34.0.0" ] || fail "build-tools;34.0.0 missing in $SDK"
  export PATH="$SDK/platform-tools:$SDK/build-tools/34.0.0:$PATH"
  log "SDK ok: $SDK"
}

# ---------------------------------------------------------------- opencode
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

# ------------------------------------------------------------------ helpers
gradle_run() {
  chmod +x gradlew 2>/dev/null || true
  log "gradlew $*"
  ( cd "$WORK_DIR" && \
    ANDROID_HOME="$SDK" ANDROID_SDK_ROOT="$SDK" \
    ./gradlew --no-daemon --console=plain --stacktrace "$@" ) 2>&1 | tee -a "$BUILD_LOG"
  return "${PIPESTATUS[0]}"
}

set_identity() {
  APP_NAME="$PROJECT_NAME" python3 - "$WORK_DIR" <<'PY' || return 1
import json, os, re, sys

work = sys.argv[1]
raw = os.environ.get("APP_NAME", "app")

slug = re.sub(r"[^a-z0-9_]+", "_", raw.lower()).strip("_")[:40] or "app"
if slug[0].isdigit():
    slug = "a" + slug
pkg = "com.artgen." + slug

parts = []
for token in re.split(r"[-_\s]+", raw):
    if not token:
        continue
    if token.lower() in ("3d", "2d", "ui", "ux", "ar", "vr", "ai"):
        parts.append(token.upper())
    else:
        parts.append(token[:1].upper() + token[1:].lower())
label = " ".join(parts) or "Artgen App"

gradle = os.path.join(work, "app", "build.gradle.kts")
text = open(gradle).read()
text = text.replace('applicationId = "com.artgen.app"',
                    'applicationId = "%s"' % pkg)
open(gradle, "w").write(text)

strings = os.path.join(work, "app", "src", "main", "res", "values", "strings.xml")
xml = open(strings).read()
xml = re.sub(r"<string name=\"app_name\">.*?</string>",
             '<string name="app_name">%s</string>' % label, xml)
open(strings, "w").write(xml)

print(json.dumps({"application_id": pkg, "app_name": label}))
PY
  log "identity: $(grep -m1 'applicationId' "$WORK_DIR/app/build.gradle.kts" | tr -d ' ')"
  log "label: $(grep -m1 'app_name' "$WORK_DIR/app/src/main/res/values/strings.xml")"
}

validate_apk() {
  local apk
  apk="$(find "$WORK_DIR/app/build/outputs/apk/debug" -name '*.apk' 2>/dev/null | head -1)"
  [ -n "$apk" ] || fail "no debug APK produced"
  [ -f "$apk" ] || fail "APK path vanished: $apk"

  local size
  size="$(wc -c < "$apk" | tr -d ' ')"
  log "APK: $apk ($size bytes)"
  [ "$size" -gt 512000 ] || fail "APK too small (${size} bytes <= 500 KB)"

  unzip -t "$apk" >/dev/null 2>&1 || fail "APK is not a valid zip"
  unzip -Z1 "$apk" > /tmp/apk_entries.txt 2>/dev/null || fail "could not list APK entries"
  grep -qx 'AndroidManifest.xml' /tmp/apk_entries.txt || fail "APK has no AndroidManifest.xml"

  if [ "$TASK_TYPE" = "web_to_apk" ]; then
    grep -qx 'assets/www/index.html' /tmp/apk_entries.txt \
      || fail "APK is missing assets/www/index.html"
    log "assets/www bundled ok"
  fi

  local aapt=""
  aapt="$(ls "$SDK"/build-tools/*/aapt2 2>/dev/null | sort -V | tail -1)"
  if [ -n "$aapt" ]; then
    "$aapt" dump badging "$apk" 2>/dev/null | head -4 | tee -a "$BUILD_LOG" || true
  else
    aapt="$(ls "$SDK"/build-tools/*/aapt 2>/dev/null | sort -V | tail -1)"
    [ -n "$aapt" ] && "$aapt" dump badging "$apk" 2>/dev/null | head -4 | tee -a "$BUILD_LOG" || true
  fi

  cp -f "$apk" "$APK_OUT" || fail "could not copy APK to $APK_OUT"
  [ -s "$APK_OUT" ] || fail "copied APK is empty"
  log "APK ready: $APK_OUT"
}

# --------------------------------------------------------------- agent bits
write_android_prompts() {
  local skill_text qa_text
  skill_text="$(cat "$SKILLS_DIR/android-builder/SKILL.md")"
  qa_text="$(cat "$SKILLS_DIR/qa-verifier/SKILL.md")"

  {
    echo "You are the ARCHITECT for a native Android app (Kotlin + AndroidX)."
    echo
    echo "PRODUCT BRIEF:"
    printf '%s\n\n' "$PROMPT"
    printf '=== SKILL: android-builder ===\n%s\n\n' "$skill_text"
    printf '=== SKILL: qa-verifier ===\n%s\n\n' "$qa_text"
    if [ -n "$MEMORY_TEXT" ]; then
      printf '=== AGENT MEMORY: generic lessons, never repeat them ===\n%s\n\n' "$MEMORY_TEXT"
    fi
    printf '%s\n\n' "$READ_GATE"
    cat <<'STATIC'
The starter project is already in this directory: Gradle 8.9 wrapper, AGP
8.6.1, Kotlin 1.9.25, compileSdk 34, minSdk 24, JDK 17, Material 3.

YOUR ONLY JOB: write SPEC.md (under 100 lines) covering
1. Screens (activities/fragments) and navigation.
2. State model and where it lives (ViewModel? saved instance state?).
3. View layout (XML files you will create/change).
4. Pure Kotlin logic that unit tests can cover.
5. Build/verify plan (testDebugUnitTest assembleDebug).

Do not write source files yet. Keep build.gradle.kts and the Gradle wrapper
pinned exactly as they are (you may add a dependency only if unavoidable).

Use the Context7 MCP server for current AndroidX/Material API docs when the
brief depends on them. If it is rate-limited or times out, proceed with your
own knowledge and do not fail.
STATIC
  } > "$WORK_DIR/.prompt_architect.txt"

  {
    echo "You are the BUILDER for a native Android app (Kotlin + AndroidX)."
    echo "Read SPEC.md first."
    echo
    echo "PRODUCT BRIEF:"
    printf '%s\n\n' "$PROMPT"
    printf '=== SKILL: android-builder ===\n%s\n\n' "$skill_text"
    printf '=== SKILL: qa-verifier ===\n%s\n\n' "$qa_text"
    if [ -n "$MEMORY_TEXT" ]; then
      printf '=== AGENT MEMORY: generic lessons, never repeat them ===\n%s\n\n' "$MEMORY_TEXT"
    fi
    printf '%s\n\n' "$READ_GATE"
    cat <<'STATIC'
Implement the complete app in this directory:

- Kotlin + XML views + Material 3 components. Real working code, no TODOs.
- MainActivity.kt is currently a WebView shell: replace it (and the layout)
  with the requested native UI. Keep AppConfig.kt only if it still helps.
- Put pure logic in plain Kotlin classes so app/src/test unit tests can cover
  it. Add tests under app/src/test/java/com/artgen/app/.
- Do NOT change the Gradle wrapper, AGP/Kotlin versions, compileSdk/minSdk, or
  the package `com.artgen.app` namespace. applicationId may stay as is; the
  build script rewrites it.
- Do NOT run long-lived emulators. You may run `./gradlew --no-daemon
  testDebugUnitTest` once if you need a quick signal.
- Do not delete SPEC.md.

When finished, stop. The pipeline runs testDebugUnitTest assembleDebug.

Use the Context7 MCP server for current AndroidX/Material API docs when the
brief depends on them. If it is rate-limited or times out, proceed and do not
fail the build.
STATIC
  } > "$WORK_DIR/.prompt_builder.txt"
}

write_repair_prompt() {
  local failures="$1" skill_text qa_text
  skill_text="$(cat "$SKILLS_DIR/android-builder/SKILL.md")"
  qa_text="$(cat "$SKILLS_DIR/qa-verifier/SKILL.md")"
  {
    echo "You are the BUILDER in repair mode. The Gradle build failed."
    echo
    printf '=== SKILL: android-builder ===\n%s\n\n' "$skill_text"
    printf '=== SKILL: qa-verifier ===\n%s\n\n' "$qa_text"
    if [ -n "$MEMORY_TEXT" ]; then
      printf '=== AGENT MEMORY: generic lessons, never repeat them ===\n%s\n\n' "$MEMORY_TEXT"
    fi
    printf '%s\n\n' "$READ_GATE"
    echo "EXACT FAILURE OUTPUT:"
    printf '%s\n\n' "$failures"
    cat <<'STATIC'
Fix the root cause in this directory, then stop.
- Change the minimum necessary. Do not rewrite the app from scratch.
- Never hide failures (@Suppress, deleting tests, empty catches).
- Keep the pinned Gradle/AGP/Kotlin/SDK versions and the com.artgen.app
  namespace. Do not leave a Gradle daemon running.
STATIC
  } > "$WORK_DIR/.prompt_repair.txt"
}

OC_CFG="/tmp/oc_builder_cfg.json"

# Context7 docs MCP, exactly like senior_agent.sh: Architect/Builder only, and a
# cold npx start or a rate limit must never fail the build.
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

# run_agent <prompt-file> <stage-label> [1 = load the Context7 docs MCP]
# Batch B2: Context7 is also enabled for repairs (Repair #1/#2), since AndroidX
# API drift is a common repair failure. A cold/rate-limited MCP never fails.
# Delegates to _shared/retry_agent.sh: bounded retries on 429/502/503/timeout,
# automatic model fallback, and /tmp/artgen_diag.json updated every call.
run_agent() {
  local prompt_file="$1" label="$2" use_cfg="${3:-0}" rc
  local side="/tmp/artgen_diag.stage" cfg_args=()
  log "STAGE: $label (model=$MODEL fallback=$FALLBACK_MODEL timeout=${STAGE_TIMEOUT}s, context7=$use_cfg)"
  [ "$use_cfg" = "1" ] && [ -s "$OC_CFG" ] && cfg_args=(--config "$OC_CFG")
  rm -f "$side"
  OPENCODE_BIN="$OPENCODE_BIN" bash "$REPO_ROOT/_shared/retry_agent.sh" \
    --stage "$label" --prompt "$prompt_file" --dir "$WORK_DIR" \
    --timeout "$STAGE_TIMEOUT" --model "$MODEL" --fallback "$FALLBACK_MODEL" \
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
  return "$rc"
}

collect_failures() {
  {
    echo "--- android_build.log (tail 120) ---"
    tail -120 "$BUILD_LOG" 2>/dev/null
    if [ -d "$WORK_DIR/app/build/reports/tests" ]; then
      echo "--- unit test failures ---"
      grep -rhoE "([A-Za-z0-9_]+Test\.[A-Za-z0-9_]+)[^\n]{0,120}" \
        "$WORK_DIR/app/build/reports/tests" 2>/dev/null | head -20
    fi
  } 2>/dev/null
}

# ------------------------------------------------------------------- setup
log "PROJECT=$PROJECT_NAME TYPE=$TASK_TYPE WORK_DIR=$WORK_DIR"
ensure_android_sdk
java -version 2>&1 | head -2 | tee -a "$BUILD_LOG"

rm -rf "$WORK_DIR"
mkdir -p "$WORK_DIR"
cp -a "$TEMPLATE"/. "$WORK_DIR"/
chmod +x "$WORK_DIR/gradlew"
set_identity || fail "could not apply app identity"

# ---------------------------------------------------------------- web_to_apk
web_to_apk() {
  local src tar src_dir dist
  if ! src="$(resolve_web_source 2>&1)"; then
    fail "$src"
  fi
  log "source project: $src"

  tar="/tmp/${src}.tar.gz"
  src_dir="/tmp/android_web/${src}"
  rm -rf /tmp/android_web
  mkdir -p "$src_dir"

  fetch_web_archive "$src" "$tar"

  python3 - "$tar" "$src_dir" <<'PY' || fail "archive unpack failed or unsafe"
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
entries = [e for e in os.listdir(dest) if not e.startswith(".")]
if len(entries) == 1 and os.path.isdir(os.path.join(dest, entries[0])):
    top = os.path.join(dest, entries[0])
    for name in os.listdir(top):
        os.replace(os.path.join(top, name), os.path.join(dest, name))
    os.rmdir(top)
print("unpacked", len(os.listdir(dest)), "entries")
PY

  if [ -f "$src_dir/package.json" ]; then
    log "npm install"
    ( cd "$src_dir" && npm install --no-audit --no-fund ) 2>&1 | tee -a "$BUILD_LOG" \
      || fail "npm install failed"

    if node -e "const p=require('$src_dir/package.json');process.exit((p.scripts||{}).build?0:1)" 2>/dev/null; then
      local build_script
      build_script="$(node -e "const p=require('$src_dir/package.json');console.log((p.scripts||{}).build||'')")"
      log "npm run build ($build_script)"
      if printf '%s' "$build_script" | grep -q 'vite'; then
        ( cd "$src_dir" && npm run build -- --base=./ ) 2>&1 | tee -a "$BUILD_LOG" \
          || fail "npm run build failed"
      else
        ( cd "$src_dir" && npm run build ) 2>&1 | tee -a "$BUILD_LOG" \
          || fail "npm run build failed"
      fi
    else
      log "no build script; treating the tree as static"
    fi
  fi

  dist=""
  for cand in dist build out; do
    [ -f "$src_dir/$cand/index.html" ] && { dist="$src_dir/$cand"; break; }
  done
  if [ -z "$dist" ] && [ -f "$src_dir/index.html" ]; then dist="$src_dir"; fi
  [ -n "$dist" ] || fail "no built web output (dist/ or index.html) in $src"

  rm -rf "$WORK_DIR/app/src/main/assets/www"
  mkdir -p "$WORK_DIR/app/src/main/assets/www"
  cp -a "$dist"/. "$WORK_DIR/app/src/main/assets/www"/
  log "copied $(find "$WORK_DIR/app/src/main/assets/www" -type f | wc -l | tr -d ' ') web files into assets/www"

  # Absolute /assets/... references would resolve outside assets/www inside the
  # appassets origin, so make every root-absolute URL relative.
  python3 - "$WORK_DIR/app/src/main/assets/www" <<'PY'
import os, re, sys
root = sys.argv[1]
changed = 0
for dirpath, _dirs, names in os.walk(root):
    for name in names:
        if not name.endswith((".html", ".js", ".css")):
            continue
        path = os.path.join(dirpath, name)
        try:
            text = open(path, encoding="utf-8").read()
        except (UnicodeDecodeError, OSError):
            continue
        new = re.sub(r'(src|href)="/(?!/)', r'\1="./', text)
        new = new.replace("url(/", "url(./")
        if new != text:
            open(path, "w", encoding="utf-8").write(new)
            changed += 1
print("root-absolute URL rewrites:", changed)
PY

  gradle_run testDebugUnitTest assembleDebug || fail "gradle build failed (web_to_apk)"
}

# --------------------------------------------------------------- android_apk
android_apk() {
  ensure_opencode || fail "opencode install failed"
  write_android_prompts

  # Stage 1 — architect
  local attempt spec_ok=0
  write_oc_cfg
  for attempt in 1 2; do
    run_agent "$WORK_DIR/.prompt_architect.txt" "architect (attempt $attempt)" 1
    if [ -s "$WORK_DIR/SPEC.md" ] && [ "$(wc -c < "$WORK_DIR/SPEC.md")" -gt 150 ]; then
      spec_ok=1
      break
    fi
    log "SPEC.md missing or too short; retrying architect"
  done
  [ "$spec_ok" -eq 1 ] || fail "architect produced no usable SPEC.md"
  log "SPEC.md ok ($(wc -c < "$WORK_DIR/SPEC.md") bytes)"

  # Stage 2 — builder
  run_agent "$WORK_DIR/.prompt_builder.txt" "builder" 1

  # Stage 3 — build + repair loop (max 2)
  local try failures
  for try in 0 1 2; do
    if [ "$try" -gt 0 ]; then
      log "REPAIR ITERATION $try/2"
      failures="$(collect_failures)"
      python3 "$REPO_ROOT/_shared/learn.py" --qa-report "$WORK_DIR/qa_report.json" --build-log "$BUILD_LOG" --task-type "$TASK_TYPE" --code "$FAIL_CODE" --stage "repair $try" --out /tmp/artgen_lessons.md >>"$BUILD_LOG" 2>&1 || true
      write_repair_prompt "$failures"
      run_agent "$WORK_DIR/.prompt_repair.txt" "repair $try" 1
    fi
    log "VERIFY (attempt $((try + 1))/3)"
    if gradle_run testDebugUnitTest assembleDebug; then
      return 0
    fi
    log "gradle failed on attempt $((try + 1))"
  done
  return 1
}

# ------------------------------------------------------------------ execute
if [ "$TASK_TYPE" = "web_to_apk" ]; then
  web_to_apk
else
  android_apk || fail "android_apk failed after 2 repair iterations"
fi

validate_apk
cp -f "$BUILD_LOG" "$WORK_DIR/android_build.log" 2>/dev/null || true

# Project memory + clean source archive, so the next build of this same project
# can be an incremental upgrade instead of a fresh start. The archive keeps the
# <project>/ top directory, matching senior_agent.sh and preview-app.yml.
python3 "$REPO_ROOT/_shared/context_md.py" "$WORK_DIR" "$PROJECT_NAME" "$TASK_TYPE" "$PROMPT" 0 >>"$BUILD_LOG" 2>&1 \
  || log "WARN: CONTEXT.md writer failed"
log "CONTEXT.md: $(wc -c < "$WORK_DIR/CONTEXT.md" 2>/dev/null || echo 0) bytes"

ARCHIVE="/tmp/${PROJECT_NAME}.tar.gz"
rm -f "$ARCHIVE"
tar \
  --exclude='.gradle' \
  --exclude='build' \
  --exclude='.git' \
  --exclude='node_modules' \
  --exclude='.env' \
  --exclude='.env.*' \
  --exclude='*.log' \
  --exclude='.prompt_*' \
  --exclude='local.properties' \
  --exclude='.idea' \
  --exclude='captures' \
  -czf "$ARCHIVE" -C "$(dirname "$WORK_DIR")" "$(basename "$WORK_DIR")" 2>>"$BUILD_LOG" || true
if [ -s "$ARCHIVE" ]; then
  log "source archive: $ARCHIVE ($(wc -c < "$ARCHIVE") bytes)"
else
  log "WARN: source archive was not created"
fi

echo "VERIFIED" > "$WORK_DIR/STATUS"
python3 "$REPO_ROOT/_shared/diag.py" ok --stage "gradle" --model "$MODEL" \
  --attempts 0 --detail "testDebugUnitTest assembleDebug passed" >>"$BUILD_LOG" 2>&1 || true
log "STATUS=VERIFIED apk=$APK_OUT diag=OK"
echo "ANDROID_DIAG_CODE=OK"
echo "APK_PATH=$APK_OUT"
echo "APK_SIZE=$(wc -c < "$APK_OUT" | tr -d ' ')"
echo "SOURCE_ARCHIVE=$ARCHIVE"
exit 0
