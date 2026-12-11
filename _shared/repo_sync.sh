#!/usr/bin/env bash
# _shared/repo_sync.sh — give every project its own private home.
#
#   ARTGEN25/<project>  (private)  ← code + CONTEXT.md + SPEC.md + CHANGELOG.md
#
# One project, one repo, zero mixing: the next upgrade of that project clones
# this repo, never a sibling project. Drive keeps the runnable archive for
# preview/incremental; this repo keeps the readable source of truth.
#
# Inputs (env):
#   PROJECT_NAME   required, [A-Za-z0-9_-]
#   WORK_DIR       default /tmp/product_work/$PROJECT_NAME
#   TASK_ID        optional, recorded in CHANGELOG.md
#   TASK_TYPE      optional, recorded in CHANGELOG.md
#   ARTGEN_PAT     required to create/push; when absent the step skips cleanly
#   REPO_OWNER     default ARTGEN25
#
# Outputs:
#   stdout PROJECT_REPO_URL=<url> (and PROJECT_REPO_CREATED=0|1)
#   $GITHUB_ENV entries when available
#
# Exit: 0 on success AND on a clean skip; non-zero only on a real failure.

set -uo pipefail

PROJECT_NAME="${PROJECT_NAME:-}"
WORK_DIR="${WORK_DIR:-/tmp/product_work/$PROJECT_NAME}"
TASK_ID="${TASK_ID:-product-build}"
TASK_TYPE="${TASK_TYPE:-web_3d}"
REPO_OWNER="${REPO_OWNER:-ARTGEN25}"
PAT="${ARTGEN_PAT:-}"

log() { printf '[repo-sync] %s\n' "$*"; }

if [ -z "$PROJECT_NAME" ]; then
  log "ERROR: PROJECT_NAME is required"
  exit 2
fi
if ! printf '%s' "$PROJECT_NAME" | grep -Eq '^[A-Za-z0-9_-]{1,64}$'; then
  log "ERROR: PROJECT_NAME must be 1-64 chars [A-Za-z0-9_-]"
  exit 2
fi
if [ ! -d "$WORK_DIR" ]; then
  log "skip: no source tree at $WORK_DIR"
  exit 0
fi
if [ -z "$PAT" ]; then
  log "skip: ARTGEN_PAT not configured (Drive web_builds remains the only copy)"
  exit 0
fi

[ -n "${GITHUB_ACTIONS:-}" ] && echo "::add-mask::$PAT"
export GIT_TERMINAL_PROMPT=0
export GIT_ASKPASS=/bin/true

scrub() { sed "s/${PAT}/***/g"; }

API="https://api.github.com"
REPO_FULL="${REPO_OWNER}/${PROJECT_NAME}"
REPO_URL="https://github.com/${REPO_FULL}"
CREATED=0

api() {
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -sS -X "$method" "${API}${path}" \
      -H "Authorization: Bearer ${PAT}" \
      -H "Accept: application/vnd.github+json" \
      -H "X-GitHub-Api-Version: 2022-11-28" \
      -d "$body" -w '\n%{http_code}'
  else
    curl -sS -X "$method" "${API}${path}" \
      -H "Authorization: Bearer ${PAT}" \
      -H "Accept: application/vnd.github+json" \
      -H "X-GitHub-Api-Version: 2022-11-28" \
      -w '\n%{http_code}'
  fi
}

# ---------------------------------------------------------------- create repo
resp="$(api GET "/repos/${REPO_FULL}" 2>/dev/null || true)"
code="$(printf '%s' "$resp" | tail -1)"
if [ "$code" != "200" ]; then
  payload="$(PROJECT_NAME="$PROJECT_NAME" python3 - <<'PY'
import json, os
print(json.dumps({
    "name": os.environ["PROJECT_NAME"],
    "private": True,
    "auto_init": False,
    "has_issues": False,
    "has_wiki": False,
    "description": "ARTGEN project %s (private) — code + CONTEXT/SPEC/CHANGELOG" % os.environ["PROJECT_NAME"],
}))
PY
)"
  resp="$(api POST "/user/repos" "$payload" 2>/dev/null || true)"
  code="$(printf '%s' "$resp" | tail -1)"
  if [ "$code" = "404" ] || [ "$code" = "403" ]; then
    # Owner is an organisation, not the authenticated user.
    resp="$(api POST "/orgs/${REPO_OWNER}/repos" "$payload" 2>/dev/null || true)"
    code="$(printf '%s' "$resp" | tail -1)"
  fi
  if [ "$code" = "201" ] || [ "$code" = "200" ]; then
    CREATED=1
    log "created private repo ${REPO_FULL}"
  elif [ "$code" = "422" ]; then
    log "repo ${REPO_FULL} already exists (422) — continuing"
  else
    log "WARN: could not create ${REPO_FULL} (HTTP ${code}); Drive archive kept"
    exit 0
  fi
fi

# ------------------------------------------------------------------- staging
STAGE="$(mktemp -d /tmp/repo_sync.XXXXXX)"
trap 'rm -rf "$STAGE"' EXIT

CLONE_URL="https://x-access-token:${PAT}@github.com/${REPO_FULL}.git"
if git clone --quiet "$CLONE_URL" "$STAGE/repo" 2>/dev/null; then
  log "cloned existing ${REPO_FULL}"
else
  log "empty/new repo — starting a fresh history"
  mkdir -p "$STAGE/repo"
  git -C "$STAGE/repo" init -q -b main
  git -C "$STAGE/repo" remote add origin "$CLONE_URL"
fi

cd "$STAGE/repo" || exit 0
find . -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +

# Copy the clean source tree (never node_modules/.git/dist/qa screenshots).
tar -C "$WORK_DIR" \
  --exclude='node_modules' \
  --exclude='.venv' \
  --exclude='.git' \
  --exclude='.env' \
  --exclude='.env.*' \
  --exclude='dist' \
  --exclude='build' \
  --exclude='.gradle' \
  --exclude='__pycache__' \
  --exclude='*.log' \
  --exclude='.server.pid' \
  --exclude='.prompt_*' \
  --exclude='STATUS' \
  --exclude='qa_report.json' \
  --exclude='qa_*.png' \
  --exclude='qa_report.json' \
  -cf - . | tar -xf - || { log "WARN: copy failed"; exit 0; }

if [ ! -f .gitignore ]; then
  cat > .gitignore <<'EOF'
node_modules/
.venv/
dist/
build/
.gradle/
__pycache__/
.env
.env.*
*.log
.server.pid
.prompt_*
EOF
fi

# Required project files: SPEC.md and CONTEXT.md are written by the pipeline;
# CHANGELOG.md is maintained here so the repo explains itself on first open.
STATUS_VALUE="$(cat "$WORK_DIR/STATUS" 2>/dev/null || echo UNKNOWN)"
# Keep the repo self-describing even for a failed first build: the pipeline
# writes CONTEXT.md/SPEC.md only after a verified build, so stub them here.
if [ ! -f CONTEXT.md ]; then
  {
    printf '# CONTEXT — %s\n\n' "$PROJECT_NAME"
    printf '> Not generated by the pipeline: last build STATUS=%s.\n' "$STATUS_VALUE"
    printf '> Re-run the build for a full stack/entrypoint/QA summary.\n'
  } > CONTEXT.md
fi
if [ ! -f SPEC.md ]; then
  {
    printf '# SPEC — %s\n\n' "$PROJECT_NAME"
    printf '> Not generated by the pipeline: last build STATUS=%s.\n' "$STATUS_VALUE"
  } > SPEC.md
fi
if [ ! -f CHANGELOG.md ]; then
  {
    printf '# Changelog — %s\n\n' "$PROJECT_NAME"
    printf 'One line per build. Newest first.\n\n'
  } > CHANGELOG.md
fi
ENTRY="- $(date -u +%Y-%m-%d) task \`${TASK_ID}\` (${TASK_TYPE}) → ${STATUS_VALUE}"
if ! grep -Fqx -- "$ENTRY" CHANGELOG.md; then
  python3 - CHANGELOG.md "$ENTRY" <<'PY' || printf '%s\n' "$ENTRY" >> CHANGELOG.md
import sys
path, entry = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as fh:
    text = fh.read()
marker = "One line per build. Newest first.\n\n"
if marker in text:
    head, tail = text.split(marker, 1)
    text = head + marker + entry + "\n" + tail
else:
    text = text.rstrip() + "\n" + entry + "\n"
with open(path, "w", encoding="utf-8") as fh:
    fh.write(text)
PY
fi

git config user.name "Verma"
git config user.email "vermathesv9229@gmail.com"
git add -A

if git diff --cached --quiet; then
  log "already up to date for ${PROJECT_NAME}"
else
  git commit -q -m "build(${PROJECT_NAME}): ${TASK_ID} (${TASK_TYPE}) ${STATUS_VALUE}"
fi

pushed=0
for attempt in 1 2 3; do
  if git push --quiet origin HEAD:main 2>&1 | scrub; then
    pushed=1
    break
  fi
  sleep $((attempt * 3))
  git pull --rebase --quiet origin main 2>&1 | scrub || true
done
if [ "$pushed" -ne 1 ]; then
  log "WARN: push failed for ${REPO_FULL}; Drive archive kept"
  exit 0
fi

# New repos can default to another branch name; make main authoritative.
api PATCH "/repos/${REPO_FULL}" '{"default_branch":"main"}' >/dev/null 2>&1 || true

log "pushed ${PROJECT_NAME} -> ${REPO_URL}"
echo "PROJECT_REPO_URL=${REPO_URL}"
echo "PROJECT_REPO_CREATED=${CREATED}"
if [ -n "${GITHUB_ENV:-}" ]; then
  {
    echo "PROJECT_REPO_URL=${REPO_URL}"
    echo "PROJECT_REPO_CREATED=${CREATED}"
  } >> "$GITHUB_ENV"
fi
exit 0
