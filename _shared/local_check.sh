#!/usr/bin/env bash
# _shared/local_check.sh — fast bounded local checks for the Builder loop.
#
# usage: local_check.sh <work_dir> <task_type>
#
# Runs only short, one-off checks (never starts a long-lived server):
#   JS/TS  (package.json): tsc --noEmit (if tsconfig + tsc), npm test, npm run build
#   Python (requirements/py): compileall, pytest (if tests exist + pytest available)
#   Static HTML/JS: node --check on *.js + index.html entry existence
#
# On failure prints a concise last-60-lines summary per failed check and exits
# non-zero. On success prints LOCAL_CHECK_OK and exits 0.

set -uo pipefail

WORK_DIR="${1:-}"
TASK_TYPE="${2:-web_3d}"
if [ -z "$WORK_DIR" ] || [ ! -d "$WORK_DIR" ]; then
  echo "LOCAL_CHECK_ERROR: work_dir missing: ${WORK_DIR:-<empty>}" >&2
  exit 2
fi
WORK_DIR="$(cd "$WORK_DIR" && pwd)"

TMP_DIR="$(mktemp -d /tmp/artgen_local_check.XXXXXX)" || exit 2
trap 'rm -rf "$TMP_DIR"' EXIT

FAILED=0
CHECKS=0

note() { printf '[local_check] %s\n' "$*"; }

fail_check() {
  local name="$1" rc="$2" log="$3"
  FAILED=$((FAILED + 1))
  echo "LOCAL_CHECK_FAIL check=$name rc=$rc" >&2
  if [ -s "$log" ]; then
    tail -n 60 "$log" >&2
  else
    echo "(no output)" >&2
  fi
  echo "LOCAL_CHECK_FAIL_END check=$name" >&2
}

run_check() {
  local name="$1" secs="$2"
  shift 2
  CHECKS=$((CHECKS + 1))
  local log="$TMP_DIR/$name.log" rc=0
  note "run $name (cap ${secs}s): $*"
  ( cd "$WORK_DIR" && timeout -k 5 "$secs" "$@" ) >"$log" 2>&1
  rc=$?
  if [ "$rc" -ne 0 ]; then
    fail_check "$name" "$rc" "$log"
    return 1
  fi
  return 0
}

prune_names=( -name node_modules -o -name .git -o -name dist -o -name build
  -o -name .next -o -name coverage -o -name .venv -o -name __pycache__ )

# ---------------------------------------------------------------- JS / TS
if [ -f "$WORK_DIR/package.json" ]; then
  note "detected JS/TS project (task_type=$TASK_TYPE)"

  if [ -f "$WORK_DIR/tsconfig.json" ]; then
    if [ -x "$WORK_DIR/node_modules/.bin/tsc" ] || command -v tsc >/dev/null 2>&1; then
      run_check tsc 120 npx --no-install tsc --noEmit || true
    else
      note "tsc unavailable; skip tsc --noEmit"
    fi
  fi

  test_script="$(python3 - "$WORK_DIR/package.json" <<'PY' 2>/dev/null || true
import json, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        data = json.load(fh)
except Exception:
    raise SystemExit(0)
scripts = data.get("scripts") if isinstance(data, dict) else None
if isinstance(scripts, dict):
    print(str(scripts.get("test") or "").strip())
PY
)"
  if [ -n "$test_script" ]; then
    if printf '%s' "$test_script" | grep -Eqi '(^|[[:space:]])(--watch|-w)([[:space:]]|$)|nodemon|webpack-dev-server|next dev|react-scripts start|ng serve|vite([[:space:]]|$).*--host'; then
      note "test script looks like a watch/server; skip npm test"
    else
      run_check npm_test 120 env CI=1 BROWSER=none npm test --if-present || true
    fi
  fi

  run_check npm_build 180 env CI=1 npm run build --if-present || true
fi

# ---------------------------------------------------------------- Python
has_python=0
if [ -f "$WORK_DIR/requirements.txt" ] || [ -f "$WORK_DIR/pyproject.toml" ]; then
  has_python=1
fi
if [ "$has_python" -eq 0 ] && find "$WORK_DIR" \( "${prune_names[@]}" \) -prune \
    -o -type f -name '*.py' -print -quit 2>/dev/null | grep -q .; then
  has_python=1
fi

if [ "$has_python" -eq 1 ]; then
  note "detected Python project"
  run_check compileall 60 python3 -m compileall -q . || true

  has_py_tests=0
  if [ -d "$WORK_DIR/tests" ] || find "$WORK_DIR" \( "${prune_names[@]}" \) -prune \
      -o -type f \( -name 'test_*.py' -o -name '*_test.py' \) -print -quit 2>/dev/null | grep -q .; then
    has_py_tests=1
  fi
  if [ "$has_py_tests" -eq 1 ]; then
    if python3 -c 'import pytest' >/dev/null 2>&1; then
      run_check pytest 90 python3 -m pytest -q || true
    else
      note "pytest unavailable; skip pytest -q"
    fi
  fi
fi

# ---------------------------------------------------------------- JS syntax
if command -v node >/dev/null 2>&1; then
  while IFS= read -r -d '' abs_file; do
    rel_file="${abs_file#"$WORK_DIR"/}"
    CHECKS=$((CHECKS + 1))
    js_log="$TMP_DIR/node_check.log"
    ( cd "$WORK_DIR" && timeout -k 5 15 node --check "$rel_file" ) >"$js_log" 2>&1
    js_rc=$?
    if [ "$js_rc" -ne 0 ]; then
      fail_check "node_check:$rel_file" "$js_rc" "$js_log"
    fi
  done < <(find "$WORK_DIR" \( "${prune_names[@]}" \) -prune \
      -o -type f -name '*.js' -print0 2>/dev/null | sort -z)
fi

# -------------------------------------------------- static HTML/JS entry
if [ ! -f "$WORK_DIR/package.json" ] && [ "$has_python" -eq 0 ]; then
  CHECKS=$((CHECKS + 1))
  if [ ! -f "$WORK_DIR/index.html" ]; then
    entry_log="$TMP_DIR/html_entry.log"
    echo "missing index.html entry for static HTML/JS project in $WORK_DIR" >"$entry_log"
    fail_check html_entry 1 "$entry_log"
  fi
fi

if [ "$FAILED" -ne 0 ]; then
  echo "LOCAL_CHECK_FAILED checks=$CHECKS failed=$FAILED" >&2
  exit 1
fi
echo "LOCAL_CHECK_OK checks=$CHECKS"
exit 0
