#!/usr/bin/env bash
# _shared/preview_boot.sh — install, build and serve a packed project for a
# public Auto-Preview tunnel.
#
# usage: preview_boot.sh [work_dir] [port]
#
# Behaviour
#   1. artgen.run.json is honoured when it exists (install / build / start).
#   2. Otherwise the stack is auto-detected, so projects packed BEFORE the
#      contract existed (e.g. solar-3d-lab) still preview cleanly:
#        package.json + build script -> npm install, npm run build, serve the
#                                       static dist/ (or build/, out/) with
#                                       python http.server — no Vite host check
#        package.json + start/dev     -> npm start / npm run dev on 0.0.0.0
#        requirements.txt / app.py    -> pip install, uvicorn / python3 <entry>
#        index.html                   -> python3 -m http.server
#   3. Waits up to 60s for 127.0.0.1:$PORT to answer HTTP < 400.
#
# Outputs
#   /tmp/preview_app.log   server + build log (never contains a URL)
#   /tmp/preview_app.pid   pid of the background process group
#   /tmp/preview_meta.json {"ok":true,"mode":...,"port":...,"command":...}
#   stdout: PREVIEW_BOOT_OK mode=<mode> port=<port>
#
# Exit: 0 when the app answers, non-zero otherwise (log tail on stderr).

set -uo pipefail

WORK_DIR="${1:-${WORK_DIR:-}}"
PORT="${2:-${PORT:-3000}}"

LOG="/tmp/preview_app.log"
PID_FILE="/tmp/preview_app.pid"
META="/tmp/preview_meta.json"
RUN_SPEC="/tmp/preview_run.env"

log() { printf '[preview] %s\n' "$*" | tee -a "$LOG"; }

fail() {
  printf '[preview] ERROR: %s\n' "$*" | tee -a "$LOG" >&2
  if [ -s "$LOG" ]; then
    echo "--- preview_app.log (tail 40) ---" | tee -a "$LOG" >&2
    tail -40 "$LOG" | tee -a "$LOG" >&2
  fi
  MSG="$*" python3 - <<'PY' > "$META" 2>/dev/null || printf '{"ok":false}\n' > "$META"
import json, os
json.dump({"ok": False, "error": os.environ.get("MSG", "")[:400]}, open("/tmp/preview_meta.json", "w"))
PY
  exit 1
}

case "$PORT" in
  ''|*[!0-9]*) fail "port must be numeric (got '$PORT')" ;;
esac
if [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
  fail "port out of range: $PORT"
fi
[ -n "$WORK_DIR" ] || fail "work_dir is required"
[ -d "$WORK_DIR" ] || fail "work_dir not found: $WORK_DIR"

: > "$LOG"
rm -f "$PID_FILE" "$META" "$RUN_SPEC"

cd "$WORK_DIR" || fail "cannot cd into $WORK_DIR"

start_bg() {
  local cmd="$1"
  setsid bash -c "cd '$PWD' && $cmd" >>"$LOG" 2>&1 &
  echo $! > "$PID_FILE"
}

wait_http() {
  local i code
  for i in $(seq 1 60); do
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 \
            "http://127.0.0.1:${PORT}/" 2>/dev/null || true)"
    case "$code" in
      2*|3*) return 0 ;;
    esac
    sleep 1
  done
  return 1
}

write_meta() {
  MODE="$1" CMD="$2" P="$PORT" python3 - <<'PY'
import json, os
json.dump({
    "ok": True,
    "mode": os.environ["MODE"],
    "port": int(os.environ["P"]),
    "command": os.environ["CMD"],
}, open("/tmp/preview_meta.json", "w"), indent=2)
PY
}

static_dir() {
  local d
  for d in dist build out; do
    if [ -f "$d/index.html" ]; then echo "$d"; return 0; fi
  done
  return 1
}

npm_has() {
  [ -f package.json ] || return 1
  node -e "const p=require('./package.json');process.exit((p.scripts||{})['$1']?0:1)" \
    >/dev/null 2>&1
}

# ---------------------------------------------------------------- run spec
# artgen.run.json -> shell variables (shlex-quoted, safe to source).
if [ -s artgen.run.json ]; then
  log "artgen.run.json found"
  python3 - "$RUN_SPEC" <<'PY' || fail "artgen.run.json is not valid JSON"
import json, shlex, sys
try:
    spec = json.load(open("artgen.run.json"))
except Exception as exc:
    sys.stderr.write("invalid artgen.run.json: %s\n" % exc)
    raise SystemExit(1)
if not isinstance(spec, dict):
    raise SystemExit(1)

def val(key):
    v = spec.get(key)
    return v if isinstance(v, str) else ""

port = spec.get("port")
lines = [
    "SPEC_INSTALL=%s" % shlex.quote(val("install")),
    "SPEC_BUILD=%s" % shlex.quote(val("build")),
    "SPEC_START=%s" % shlex.quote(val("start")),
    "SPEC_SERVE=%s" % shlex.quote(val("serve")),
    "SPEC_PORT=%s" % shlex.quote(str(port) if isinstance(port, int) else ""),
]
open(sys.argv[1], "w").write("\n".join(lines) + "\n")
PY
  # shellcheck disable=SC1090
  . "$RUN_SPEC"
  if [ -n "${SPEC_PORT:-}" ] && [ "$SPEC_PORT" != "$PORT" ]; then
    log "artgen.run.json port=$SPEC_PORT, requested $PORT"
  fi
else
  log "no artgen.run.json; auto-detecting the stack"
  SPEC_INSTALL=""; SPEC_BUILD=""; SPEC_START=""; SPEC_SERVE=""; SPEC_PORT=""
fi

# ------------------------------------------------------------- package.json
if [ -f package.json ]; then
  if [ -n "$SPEC_INSTALL" ]; then
    log "install: $SPEC_INSTALL"
    timeout 900 bash -c "$SPEC_INSTALL" >>"$LOG" 2>&1 || fail "install failed"
  else
    log "install: npm install --no-audit --no-fund"
    timeout 900 npm install --no-audit --no-fund >>"$LOG" 2>&1 || fail "npm install failed"
  fi

  BUILD_CMD="$SPEC_BUILD"
  if [ -z "$BUILD_CMD" ] && npm_has build && [ "$SPEC_SERVE" != "dev" ]; then
    BUILD_CMD="npm run build"
  fi
  if [ -n "$BUILD_CMD" ]; then
    log "build: $BUILD_CMD"
    timeout 900 bash -c "$BUILD_CMD" >>"$LOG" 2>&1 || fail "build failed"
  fi

  if [ "$SPEC_SERVE" != "dev" ] && DIR="$(static_dir)"; then
    log "serving static $DIR/ on 0.0.0.0:$PORT"
    start_bg "python3 -m http.server $PORT --bind 0.0.0.0 --directory '$DIR'"
    if wait_http; then
      write_meta "static:$DIR" "python3 -m http.server $PORT --directory $DIR"
      printf 'PREVIEW_BOOT_OK mode=static:%s port=%s\n' "$DIR" "$PORT"
      exit 0
    fi
    fail "static server did not answer on 127.0.0.1:$PORT"
  fi

  START_CMD="$SPEC_START"
  if [ -z "$START_CMD" ]; then
    if npm_has start; then
      START_CMD="npm start"
    elif npm_has dev; then
      START_CMD="npm run dev -- --host 0.0.0.0 --port $PORT"
    fi
  fi
  [ -n "$START_CMD" ] || fail "package.json has neither a build output nor a start/dev script"

  log "start: $START_CMD"
  start_bg "PORT=$PORT $START_CMD"
  if wait_http; then
    write_meta "node" "$START_CMD"
    printf 'PREVIEW_BOOT_OK mode=node port=%s\n' "$PORT"
    exit 0
  fi
  fail "node server did not answer on 127.0.0.1:$PORT"
fi

# ---------------------------------------------------------------- python
if [ -f requirements.txt ] || [ -f app.py ] || [ -f main.py ] || [ -f server.py ]; then
  if [ -f requirements.txt ]; then
    log "install: python3 -m pip install -r requirements.txt"
    timeout 900 python3 -m pip install --quiet -r requirements.txt >>"$LOG" 2>&1 \
      || fail "pip install failed"
  fi

  PYCMD=""
  if [ -f app.py ] && grep -q 'FastAPI(' app.py 2>/dev/null; then
    PYCMD="python3 -m uvicorn app:app --host 0.0.0.0 --port $PORT"
  elif [ -f main.py ] && grep -q 'FastAPI(' main.py 2>/dev/null; then
    PYCMD="python3 -m uvicorn main:app --host 0.0.0.0 --port $PORT"
  fi
  if [ -z "$PYCMD" ]; then
    PYCMD="$SPEC_START"
    if [ -z "$PYCMD" ]; then
      for cand in app.py main.py server.py; do
        [ -f "$cand" ] && { PYCMD="python3 $cand"; break; }
      done
    fi
  fi
  [ -n "$PYCMD" ] || fail "no python entrypoint (app.py / main.py / server.py)"

  log "start: $PYCMD"
  start_bg "PORT=$PORT $PYCMD"
  if wait_http; then
    write_meta "python" "$PYCMD"
    printf 'PREVIEW_BOOT_OK mode=python port=%s\n' "$PORT"
    exit 0
  fi
  fail "python server did not answer on 127.0.0.1:$PORT"
fi

# ---------------------------------------------------------------- static
if [ -f index.html ]; then
  log "serving static ./ on 0.0.0.0:$PORT"
  start_bg "python3 -m http.server $PORT --bind 0.0.0.0 --directory ."
  if wait_http; then
    write_meta "static:." "python3 -m http.server $PORT --directory ."
    printf 'PREVIEW_BOOT_OK mode=static:. port=%s\n' "$PORT"
    exit 0
  fi
  fail "static server did not answer on 127.0.0.1:$PORT"
fi

fail "no previewable stack found in $WORK_DIR"
