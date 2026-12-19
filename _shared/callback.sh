#!/usr/bin/env bash
# _shared/callback.sh — talk to the ARTGEN brain (Apps Script) and to Drive.
#
# usage:
#   callback.sh post '<json>'                                  # JSON event -> brain
#   callback.sh upload <subfolder> <file> [remote_name] [mime]  # direct Drive upload (no body bytes)
#   callback.sh upload_chunked <subfolder> <file> [remote_name] [mime]  # any size, resumable slices
#   callback.sh download_small <subfolder> <remote_name> <dest>
#   callback.sh list_assets <subfolder> [prefix]                    # files[] JSON on stdout
#   callback.sh download_chunked <subfolder> <remote_name> <dest>   # any size, 2MB slices
#
# Env: APPS_SCRIPT_URL, APPS_SCRIPT_TOKEN (never VERCEL_URL).
#
# Rules baked in:
#   * POST uses -d + -L (never -X POST) so a 302 redirect becomes a clean GET.
#   * The token is injected into the body and also sent as x-artgen-token.
#   * upload_url / tunnel_url / preview_url / pin / content_base64 are masked the
#     moment they are parsed; none of them is ever printed.
#   * HTTP bodies and credentials are never echoed, not even on failure.

set -uo pipefail

APPS_SCRIPT_URL="${APPS_SCRIPT_URL:-}"
APPS_SCRIPT_TOKEN="${APPS_SCRIPT_TOKEN:-}"

usage() {
  echo "usage: callback.sh {post|upload|upload_chunked|download_small|list_assets|download_chunked} ..." >&2
  exit 2
}

require_env() {
  if [ -z "$APPS_SCRIPT_URL" ]; then
    echo "CALLBACK_ERROR: APPS_SCRIPT_URL is not set" >&2
    exit 1
  fi
  if [ -z "$APPS_SCRIPT_TOKEN" ]; then
    echo "CALLBACK_ERROR: APPS_SCRIPT_TOKEN is not set" >&2
    exit 1
  fi
}

# inject_token <json> -> JSON with "token" added (token passed via env, never argv)
inject_token() {
  TOKEN="$APPS_SCRIPT_TOKEN" python3 - "$1" <<'PY'
import json, os, sys
raw = sys.argv[1]
try:
    obj = json.loads(raw) if raw.strip() else {}
except Exception:
    obj = {"message": raw}
if not isinstance(obj, dict):
    obj = {"value": obj}
obj["token"] = os.environ.get("TOKEN", "")
sys.stdout.write(json.dumps(obj))
PY
}

# build_body <event_type> [key value]... -> JSON with token
build_body() {
  TOKEN="$APPS_SCRIPT_TOKEN" python3 - "$@" <<'PY'
import json, os, sys
args = sys.argv[1:]
body = {"event_type": args[0] if args else ""}
rest = args[1:]
for i in range(0, len(rest) - 1, 2):
    body[rest[i]] = rest[i + 1]
body["token"] = os.environ.get("TOKEN", "")
sys.stdout.write(json.dumps(body))
PY
}

# brain_request <json-body> -> response body on stdout (caller captures it)
# Bounded retry: 4 attempts total, 3s -> 7s -> 15s backoff. Retries ONLY on
# transient failures: curl/network error, HTTP 429/5xx, or HTTP 2xx JSON that
# carries retryable:true / code == ERR_BUSY (including the Gateway envelope
# {status:"forwarded", ok:false, retryable:true}). 400/401/403 and other
# non-retryable responses fail fast. Response bodies are never echoed; only
# safe status/attempt diagnostics go to stderr.
brain_request() {
  local body="$1"
  local attempt=1 max_attempts=4 delay status rc tmp verdict
  tmp="$(mktemp /tmp/artgen_cb.XXXXXX)" || {
    echo "CALLBACK_ERROR: temp file failed" >&2
    return 1
  }
  chmod 600 "$tmp" 2>/dev/null || true

  while [ "$attempt" -le "$max_attempts" ]; do
    status=""
    if status="$(curl -sSL --max-time 18 -o "$tmp" -w '%{http_code}' \
      -H "Content-Type: application/json" \
      -H "x-artgen-token: $APPS_SCRIPT_TOKEN" \
      -d "$body" \
      "$APPS_SCRIPT_URL" 2>/dev/null)"; then
      rc=0
    else
      rc=$?
      status=""
    fi

    verdict="fatal"
    if [ "$rc" -ne 0 ]; then
      verdict="retry"
    else
      case "$status" in
        2??)
          verdict="$(CBFILE="$tmp" APPS_SCRIPT_TOKEN="$APPS_SCRIPT_TOKEN" python3 - <<'PY' 2>/dev/null || echo ok
import json, os

path = os.environ.get("CBFILE", "")
try:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        data = json.load(fh)
except Exception:
    print("ok")
    raise SystemExit(0)

if not isinstance(data, dict):
    print("ok")
    raise SystemExit(0)

inner = data.get("apps_script")
if not isinstance(inner, dict):
    inner = {}

def truthy(value):
    if value is True:
        return True
    if isinstance(value, str) and value.strip().lower() == "true":
        return True
    return False

def busy(obj):
    return truthy(obj.get("retryable")) or str(obj.get("code") or "") == "ERR_BUSY"

if busy(data) or busy(inner):
    print("retry")
else:
    print("ok")
PY
)"
          ;;
        429|5??)
          verdict="retry"
          ;;
        *)
          verdict="fatal"
          ;;
      esac
    fi

    if [ "$verdict" = "ok" ]; then
      cat "$tmp"
      rm -f "$tmp"
      return 0
    fi

    if [ "$verdict" = "retry" ] && [ "$attempt" -lt "$max_attempts" ]; then
      case "$attempt" in
        1) delay=3 ;;
        2) delay=7 ;;
        *) delay=15 ;;
      esac
      echo "CALLBACK_RETRY attempt=$attempt/$max_attempts in ${delay}s" >&2
      sleep "$delay"
      attempt=$((attempt + 1))
      continue
    fi

    # Retryable HTTP 2xx on the final attempt: hand the body back so the
    # parser reports the brain's error (with strict masking) and fails.
    if [ "$verdict" = "retry" ] && [ "$rc" -eq 0 ]; then
      case "$status" in
        2??)
          cat "$tmp"
          rm -f "$tmp"
          return 0
          ;;
      esac
    fi

    rm -f "$tmp"
    if [ "$rc" -ne 0 ]; then
      echo "CALLBACK_ERROR: transport failed (attempts=$attempt)" >&2
    else
      echo "CALLBACK_ERROR: HTTP $status (not retried)" >&2
    fi
    return 1
  done

  rm -f "$tmp"
  return 1
}

# Mask + validate a brain response. Prints only ::add-mask:: lines (safe) and
# diagnostics; never the payload itself.
# usage: RESP="<raw>" python3 - <<'PY'
brain_parse_py() {
  cat <<'PY'
import json, os, sys

import re

raw = os.environ.get("RESP", "")
if not raw.strip():
    print("CALLBACK_ERROR: empty response from brain", file=sys.stderr)
    sys.exit(1)
try:
    data = json.loads(raw)
except Exception:
    print("CALLBACK_ERROR: response was not JSON", file=sys.stderr)
    sys.exit(1)

if not isinstance(data, dict):
    data = {"value": data}

inner = data.get("apps_script", data)
if not isinstance(inner, dict):
    inner = {"value": inner}

for key in ("upload_url", "tunnel_url", "preview_url", "pin", "content_base64"):
    val = inner.get(key)
    if val:
        text = str(val)
        # Mask whole value plus any multi-line fragments.
        for line in text.splitlines():
            if line:
                print("::add-mask::%s" % line)
    val = data.get(key)
    if val and val != inner.get(key):
        for line in str(val).splitlines():
            if line:
                print("::add-mask::%s" % line)

def scrub(msg):
    text = str(msg)
    token = os.environ.get("APPS_SCRIPT_TOKEN", "")
    if token:
        text = text.replace(token, "<masked>")
    text = re.sub(r"https?://\S+", "<url>", text)
    return text[:300]

status = str(inner.get("status", "")).strip().lower()
top_ok = data.get("ok")
if status == "error" or top_ok is False:
    err = (inner.get("error") or inner.get("message") or
           data.get("error") or data.get("message") or
           inner.get("code") or data.get("code") or "unknown error")
    print("CALLBACK_ERROR: %s" % scrub(err), file=sys.stderr)
    sys.exit(1)

sys.exit(0)
PY
}

do_post() {
  local payload="$1" body resp
  body="$(inject_token "$payload")" || {
    echo "CALLBACK_ERROR: could not build request body" >&2
    return 1
  }

  if ! resp="$(brain_request "$body")"; then
    echo "CALLBACK_ERROR: transport failed" >&2
    return 1
  fi

  if ! RESP="$resp" python3 - <<<"$(brain_parse_py)"; then
    return 1
  fi

  # Optional machine-readable summary for callers that need a decision (e.g.
  # model_tier.sh QUOTA_CHECK). Strictly whitelisted keys, never tokens/URLs.
  if [ "${CALLBACK_POST_JSON:-0}" = "1" ]; then
    RESP="$resp" python3 - <<'PY'
import json, os

try:
    data = json.loads(os.environ.get("RESP", "") or "{}")
except Exception:
    data = {}
if not isinstance(data, dict):
    data = {}
inner = data.get("apps_script", data)
if not isinstance(inner, dict):
    inner = {}
out = {}
for key in ("status", "event", "event_type", "allowed", "reason", "code",
            "strong_calls", "strong_blocked", "cap",
            "remaining", "site", "site_name", "quota_period",
            "quota_limit", "quota_used",
            "tier1_hits", "tier2_hits", "tier3_hits", "ladder_failures",
            "guidance_updates", "ladder_tier", "tier", "action", "intent",
            "ok", "guidance_updated", "recorded"):
    if key in inner:
        out[key] = inner[key]
    elif key in data:
        out[key] = data[key]
print("CALLBACK_JSON=" + json.dumps(out, separators=(",", ":")))
PY
  fi

  echo "CALLBACK_POST_OK"
}

do_upload() {
  local sub="$1" file="$2" remote="${3:-}" mime="${4:-}"
  [ -n "$sub" ] && [ -n "$file" ] || usage
  [ -f "$file" ] || { echo "UPLOAD_ERROR: local file not found" >&2; return 1; }
  [ -n "$remote" ] || remote="$(basename "$file")"
  [ -n "$mime" ] || mime="application/octet-stream"

  local size body resp meta upurl init_id
  size="$(wc -c < "$file" | tr -d ' ')"
  body="$(build_body REQUEST_DRIVE_URL \
    subfolder "$sub" \
    file_name "$remote" \
    name "$remote" \
    mime_type "$mime" \
    size_bytes "$size")" || { echo "UPLOAD_ERROR: body build failed" >&2; return 1; }

  if ! resp="$(brain_request "$body")"; then
    echo "UPLOAD_ERROR: drive-url request failed" >&2
    return 1
  fi

  meta="$(mktemp "/tmp/artgen_up.XXXXXX")" || return 1
  chmod 600 "$meta" 2>/dev/null || true
  # shellcheck disable=SC2064
  trap "rm -f '$meta'" RETURN

  RESP="$resp" META="$meta" python3 - <<'PY' || { echo "UPLOAD_ERROR: drive-url response rejected" >&2; rm -f "$meta"; return 1; }
import json, os, sys

raw = os.environ.get("RESP", "")
try:
    data = json.loads(raw)
except Exception:
    print("UPLOAD_ERROR: drive-url response was not JSON", file=sys.stderr)
    sys.exit(1)
if not isinstance(data, dict):
    data = {}
inner = data.get("apps_script", data)
if not isinstance(inner, dict):
    inner = {}

for key in ("upload_url", "tunnel_url", "preview_url", "pin"):
    val = inner.get(key) or data.get(key)
    if val:
        for line in str(val).splitlines():
            if line:
                print("::add-mask::%s" % line)

if str(inner.get("status", "")).strip().lower() == "error":
    print("UPLOAD_ERROR: %s" % str(inner.get("message") or inner.get("error") or "unknown")[:300],
          file=sys.stderr)
    sys.exit(1)

upload_url = str(inner.get("upload_url") or "").strip()
if not upload_url:
    print("UPLOAD_ERROR: brain returned no upload_url", file=sys.stderr)
    sys.exit(1)

init_id = str(inner.get("file_id") or inner.get("id") or "").strip()

fd = os.open(os.environ["META"], os.O_WRONLY | os.O_TRUNC | os.O_CREAT, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(upload_url + "\n" + init_id + "\n")
PY
  [ $? -eq 0 ] || { rm -f "$meta"; return 1; }

  upurl="$(sed -n '1p' "$meta")"
  init_id="$(sed -n '2p' "$meta")"
  rm -f "$meta"

  if [ -z "$upurl" ]; then
    echo "UPLOAD_ERROR: empty upload URL" >&2
    return 1
  fi

  local upresp file_id
  if ! upresp="$(curl -fsSL --max-time 120 -T "$file" -H "Content-Type: $mime" "$upurl" 2>/dev/null)"; then
    echo "UPLOAD_ERROR: PUT to Drive failed" >&2
    return 1
  fi

  file_id="$(printf '%s' "$upresp" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = {}
print(str(d.get("id") or ""))
' 2>/dev/null || true)"

  [ -n "$file_id" ] || file_id="$init_id"
  [ -n "$file_id" ] || file_id="unknown"

  # Machine-readable id first, so workflows can build a Drive view link.
  echo "DRIVE_FILE_ID=${file_id}"
  echo "DRIVE_UPLOADED: ${sub}/${remote} (id=${file_id})"

  # Auto-register the artifact in ARTGEN_Master_Ledger (File_Registry +
  # Activity_Ledger). Best-effort: a ledger hiccup must never fail the upload,
  # so everything stays on stderr and the stdout contract above is unchanged.
  if [ "$file_id" != "unknown" ]; then
    local drive_url reg_body
    drive_url="https://drive.google.com/file/d/${file_id}/view"
    reg_body="$(build_body REGISTER_ARTIFACT \
      file_id "$file_id" \
      file_name "$remote" \
      subfolder "$sub" \
      file_size "$size" \
      mime_type "$mime" \
      drive_url "$drive_url" \
      task_id "${TASK_ID:-}" \
      run_id "${GITHUB_RUN_ID:-}")" || reg_body=""
    if [ -n "$reg_body" ] && do_post "$reg_body" >/dev/null 2>&1; then
      echo "LEDGER_REGISTERED: ${sub}/${remote}" >&2
    else
      echo "LEDGER_REGISTER_WARN: auto-registration failed (upload kept)" >&2
    fi
  fi
}

do_upload_chunked() {
  local sub="$1" file="$2" remote="${3:-}" mime="${4:-}"
  [ -n "$sub" ] && [ -n "$file" ] || usage
  [ -f "$file" ] || { echo "UPLOAD_ERROR: local file not found" >&2; return 1; }
  [ -n "$remote" ] || remote="$(basename "$file")"
  [ -n "$mime" ] || mime="application/octet-stream"

  local size body resp meta upurl init_id
  size="$(wc -c < "$file" | tr -d ' ')"
  body="$(build_body REQUEST_DRIVE_URL \
    subfolder "$sub" \
    file_name "$remote" \
    name "$remote" \
    mime_type "$mime" \
    size_bytes "$size")" || { echo "UPLOAD_ERROR: body build failed" >&2; return 1; }

  if ! resp="$(brain_request "$body")"; then
    echo "UPLOAD_ERROR: drive-url request failed" >&2
    return 1
  fi

  meta="$(mktemp "/tmp/artgen_upc.XXXXXX")" || return 1
  chmod 600 "$meta" 2>/dev/null || true
  RESP="$resp" META="$meta" python3 - <<'PY' || { echo "UPLOAD_ERROR: drive-url response rejected" >&2; rm -f "$meta"; return 1; }
import json, os, sys

raw = os.environ.get("RESP", "")
try:
    data = json.loads(raw)
except Exception:
    print("UPLOAD_ERROR: drive-url response was not JSON", file=sys.stderr)
    sys.exit(1)
if not isinstance(data, dict):
    data = {}
inner = data.get("apps_script", data)
if not isinstance(inner, dict):
    inner = {}

for key in ("upload_url", "tunnel_url", "preview_url", "pin"):
    val = inner.get(key) or data.get(key)
    if val:
        for line in str(val).splitlines():
            if line:
                print("::add-mask::%s" % line)

if str(inner.get("status", "")).strip().lower() == "error":
    print("UPLOAD_ERROR: %s" % str(inner.get("message") or inner.get("error") or "unknown")[:300],
          file=sys.stderr)
    sys.exit(1)

upload_url = str(inner.get("upload_url") or "").strip()
if not upload_url:
    print("UPLOAD_ERROR: brain returned no upload_url", file=sys.stderr)
    sys.exit(1)
init_id = str(inner.get("file_id") or inner.get("id") or "").strip()
fd = os.open(os.environ["META"], os.O_WRONLY | os.O_TRUNC | os.O_CREAT, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(upload_url + "\n" + init_id + "\n")
PY
  [ $? -eq 0 ] || { rm -f "$meta"; return 1; }

  upurl="$(sed -n '1p' "$meta")"
  init_id="$(sed -n '2p' "$meta")"
  rm -f "$meta"
  [ -n "$upurl" ] || { echo "UPLOAD_ERROR: empty upload URL" >&2; return 1; }

  # Resumable upload: sequential Content-Range slices. 1.5MiB is a multiple of
  # 256KiB (Drive's required granularity) and well under per-request limits.
  local chunk_size=1572864 offset=0 len end status chunk respfile rc
  chunk="$(mktemp /tmp/artgen_upchunk.XXXXXX)" || return 1
  respfile="$(mktemp /tmp/artgen_upresp.XXXXXX)" || { rm -f "$chunk"; return 1; }
  chmod 600 "$chunk" "$respfile" 2>/dev/null || true
  # shellcheck disable=SC2064
  trap "rm -f '$chunk' '$respfile'" RETURN

  if [ "$size" -eq 0 ]; then
    status="$(curl -sS --max-time 120 -o "$respfile" -w '%{http_code}' -X PUT \
      -H "Content-Range: bytes */0" -H "Content-Type: $mime" \
      --data-binary '' "$upurl" 2>/dev/null)" || {
      echo "UPLOAD_ERROR: empty upload PUT failed" >&2
      return 1
    }
    case "$status" in
      200|201|202|308) ;;
      *) echo "UPLOAD_ERROR: chunk upload HTTP ${status:-000}" >&2; return 1 ;;
    esac
  else
    while [ "$offset" -lt "$size" ]; do
      len=$(( size - offset ))
      [ "$len" -gt "$chunk_size" ] && len=$chunk_size
      end=$(( offset + len - 1 ))
      if ! ( set +o pipefail; tail -c +$(( offset + 1 )) "$file" 2>/dev/null | head -c "$len" > "$chunk" ); then
        echo "UPLOAD_ERROR: could not slice chunk at offset $offset" >&2
        return 1
      fi
      status="$(curl -sS --max-time 180 -o "$respfile" -w '%{http_code}' -X PUT \
        -H "Content-Range: bytes ${offset}-${end}/${size}" \
        -H "Content-Type: $mime" \
        --data-binary "@$chunk" "$upurl" 2>/dev/null)" || {
        echo "UPLOAD_ERROR: chunk PUT failed at offset $offset" >&2
        return 1
      }
      case "$status" in
        200|201|202|308) ;;
        *)
          echo "UPLOAD_ERROR: chunk upload HTTP ${status:-000} at offset $offset" >&2
          return 1
          ;;
      esac
      offset=$(( offset + len ))
    done
  fi

  local file_id
  file_id="$(RESPFILE="$respfile" python3 - <<'PY' 2>/dev/null || true
import json, os
try:
    with open(os.environ.get("RESPFILE", ""), "r", encoding="utf-8", errors="replace") as fh:
        data = json.load(fh)
except Exception:
    data = {}
if not isinstance(data, dict):
    data = {}
print(str(data.get("id") or data.get("fileId") or ""))
PY
)"
  [ -n "$file_id" ] || file_id="$init_id"
  [ -n "$file_id" ] || file_id="unknown"

  echo "DRIVE_FILE_ID=${file_id}"
  echo "DRIVE_UPLOADED: ${sub}/${remote} (id=${file_id})"

  # Best-effort ledger registration, identical contract to upload.
  if [ "$file_id" != "unknown" ]; then
    local drive_url reg_body
    drive_url="https://drive.google.com/file/d/${file_id}/view"
    reg_body="$(build_body REGISTER_ARTIFACT \
      file_id "$file_id" \
      file_name "$remote" \
      subfolder "$sub" \
      file_size "$size" \
      mime_type "$mime" \
      drive_url "$drive_url" \
      task_id "${TASK_ID:-}" \
      run_id "${GITHUB_RUN_ID:-}")" || reg_body=""
    if [ -n "$reg_body" ] && do_post "$reg_body" >/dev/null 2>&1; then
      echo "LEDGER_REGISTERED: ${sub}/${remote}" >&2
    else
      echo "LEDGER_REGISTER_WARN: auto-registration failed (upload kept)" >&2
    fi
  fi
}

do_download_small() {
  local sub="$1" remote="$2" dest="$3"
  [ -n "$sub" ] && [ -n "$remote" ] && [ -n "$dest" ] || usage

  local body resp
  body="$(build_body DOWNLOAD_SMALL_ASSET \
    subfolder "$sub" \
    file_name "$remote" \
    name "$remote")" || { echo "DOWNLOAD_ERROR: body build failed" >&2; return 1; }

  if ! resp="$(brain_request "$body")"; then
    echo "DOWNLOAD_ERROR: request failed" >&2
    return 1
  fi

  # content_base64 is consumed here and never printed, so no mask line is needed
  # (masking a multi-MB blob would itself pollute the log).
  #
  # The response is staged in a file, not an environment variable: a single env
  # value above ~128KB blows past ARG_MAX and python dies with "Argument list
  # too long" before it can decode anything.
  local respfile
  respfile="$(mktemp /tmp/artgen_dl.XXXXXX)" || {
    echo "DOWNLOAD_ERROR: temp file failed" >&2
    return 1
  }
  chmod 600 "$respfile" 2>/dev/null || true
  printf '%s' "$resp" > "$respfile"

  if ! RESPFILE="$respfile" DEST="$dest" python3 - <<'PY'; then
import base64, json, os, sys

with open(os.environ.get("RESPFILE", ""), "r", encoding="utf-8", errors="replace") as fh:
    raw = fh.read()
dest = os.environ.get("DEST", "")
try:
    data = json.loads(raw)
except Exception:
    print("DOWNLOAD_ERROR: response was not JSON", file=sys.stderr)
    sys.exit(1)
if not isinstance(data, dict):
    data = {}
inner = data.get("apps_script", data)
if not isinstance(inner, dict):
    inner = {}

for key in ("upload_url", "tunnel_url", "preview_url", "pin"):
    val = inner.get(key)
    if val:
        for line in str(val).splitlines():
            if line:
                print("::add-mask::%s" % line)

if str(inner.get("status", "")).strip().lower() == "error":
    print("DOWNLOAD_ERROR: %s" % str(inner.get("message") or inner.get("error") or "unknown")[:300],
          file=sys.stderr)
    sys.exit(1)

if inner.get("found") is False:
    print("DOWNLOAD_ERROR: asset not found", file=sys.stderr)
    sys.exit(1)

b64 = inner.get("content_base64") or ""
if not b64:
    print("DOWNLOAD_ERROR: no content_base64", file=sys.stderr)
    sys.exit(1)

try:
    blob = base64.b64decode(b64)
except Exception:
    print("DOWNLOAD_ERROR: invalid base64", file=sys.stderr)
    sys.exit(1)

parent = os.path.dirname(os.path.abspath(dest))
if parent:
    os.makedirs(parent, exist_ok=True)

fd = os.open(dest, os.O_WRONLY | os.O_TRUNC | os.O_CREAT, 0o600)
with os.fdopen(fd, "wb") as fh:
    fh.write(blob)
PY
    rm -f "$respfile"
    echo "DOWNLOAD_ERROR: decode failed" >&2
    return 1
  fi
  rm -f "$respfile"

  echo "DOWNLOAD_SMALL_OK"
}

# GET <action> key=value... -> response body on stdout.
# Used for the read-only Drive helpers, which are paged so no single response
# ever carries more than ~2MB of base64.
brain_get() {
  local action="$1"; shift
  local args=( -fsSL --max-time 30 -G -H "x-artgen-token: $APPS_SCRIPT_TOKEN"
               --data-urlencode "token=$APPS_SCRIPT_TOKEN"
               --data-urlencode "action=$action" )
  local kv
  for kv in "$@"; do
    args+=( --data-urlencode "$kv" )
  done
  curl "${args[@]}" "$APPS_SCRIPT_URL" 2>/dev/null
}

do_list_assets() {
  local sub="$1" prefix="${2:-}"
  [ -n "$sub" ] || usage

  local resp
  if ! resp="$(brain_get list_subfolder "subfolder=$sub" "prefix=$prefix")"; then
    echo "LIST_ERROR: request failed" >&2
    return 1
  fi

  # Print only the file array as JSON: the caller owns the shape, and no
  # response envelope (or accidental secret) leaks into the log.
  RESP="$resp" python3 - <<'PY'
import json, os, sys

raw = os.environ.get("RESP", "")
try:
    data = json.loads(raw)
except Exception:
    print("LIST_ERROR: response was not JSON", file=sys.stderr)
    sys.exit(1)
if not isinstance(data, dict):
    data = {}
inner = data.get("apps_script", data)
if not isinstance(inner, dict):
    inner = {}

for key in ("upload_url", "tunnel_url", "preview_url", "pin", "content_base64"):
    val = inner.get(key) or data.get(key)
    if val:
        for line in str(val).splitlines():
            if line:
                print("::add-mask::%s" % line)

if str(inner.get("status", "")).strip().lower() == "error":
    print("LIST_ERROR: %s" % str(inner.get("message") or inner.get("error") or "unknown")[:300],
          file=sys.stderr)
    sys.exit(1)

files = inner.get("files") or []
if not isinstance(files, list):
    files = []
clean = []
for f in files:
    if not isinstance(f, dict):
        continue
    clean.append({
        "name": str(f.get("name") or ""),
        "size": int(f.get("size") or 0),
        "mime_type": str(f.get("mime_type") or ""),
    })
sys.stdout.write(json.dumps(clean, separators=(",", ":")))
print("LIST_ASSETS_OK count=%d" % len(clean), file=sys.stderr)
PY
}

do_download_chunked() {
  local sub="$1" remote="$2" dest="$3"
  [ -n "$sub" ] && [ -n "$remote" ] && [ -n "$dest" ] || usage

  local chunk=1500000 offset=0 total=0 pages=0 respfile meta got eof flag
  respfile="$(mktemp /tmp/artgen_chunk.XXXXXX)" || {
    echo "DOWNLOAD_ERROR: temp file failed" >&2
    return 1
  }
  chmod 600 "$respfile" 2>/dev/null || true
  # shellcheck disable=SC2064
  trap "rm -f '$respfile'" RETURN

  mkdir -p "$(dirname "$dest")" 2>/dev/null || true
  : > "$dest" || { echo "DOWNLOAD_ERROR: cannot write dest" >&2; return 1; }

  while : ; do
    if ! brain_get download_asset_chunk \
        "subfolder=$sub" "file_name=$remote" \
        "offset=$offset" "chunk_size=$chunk" > "$respfile"; then
      echo "DOWNLOAD_ERROR: chunk request failed at offset $offset" >&2
      return 1
    fi

    # Decode this slice straight into dest; stdout carries only "bytes eof total".
    if ! meta="$(RESPFILE="$respfile" DEST="$dest" python3 - <<'PY'
import base64, json, os, sys

raw = open(os.environ["RESPFILE"], "r", encoding="utf-8", errors="replace").read()
try:
    data = json.loads(raw)
except Exception:
    print("DOWNLOAD_ERROR: chunk response was not JSON", file=sys.stderr)
    sys.exit(2)
if not isinstance(data, dict):
    data = {}
inner = data.get("apps_script", data)
if not isinstance(inner, dict):
    inner = {}

if str(inner.get("status", "")).strip().lower() == "error":
    print("DOWNLOAD_ERROR: %s" % str(inner.get("message") or inner.get("error") or "unknown")[:300],
          file=sys.stderr)
    sys.exit(1)

try:
    blob = base64.b64decode(inner.get("chunk_base64") or "")
except Exception:
    print("DOWNLOAD_ERROR: invalid chunk base64", file=sys.stderr)
    sys.exit(1)

with open(os.environ["DEST"], "ab") as fh:
    fh.write(blob)

print("%d %d %d" % (len(blob), 1 if inner.get("eof") else 0,
                    int(inner.get("total_size") or 0)))
PY
    )"; then
      return 1
    fi

    got="$(printf '%s' "$meta" | awk '{print $1}')"
    flag="$(printf '%s' "$meta" | awk '{print $2}')"
    total="$(printf '%s' "$meta" | awk '{print $3}')"
    [ -n "$got" ] || { echo "DOWNLOAD_ERROR: empty chunk at offset $offset" >&2; return 1; }

    offset=$(( offset + got ))
    pages=$(( pages + 1 ))
    [ "$flag" = "1" ] && break
    [ "$pages" -lt 64 ] || { echo "DOWNLOAD_ERROR: too many pages" >&2; return 1; }
  done

  local bytes
  bytes="$(wc -c < "$dest" | tr -d ' ')"
  if [ "$total" -gt 0 ] && [ "$bytes" != "$total" ]; then
    echo "DOWNLOAD_ERROR: size mismatch got=$bytes expected=$total" >&2
    return 1
  fi
  echo "DOWNLOAD_OK bytes=$bytes pages=$pages"
}

CMD="${1:-}"
case "$CMD" in
  post)
    shift
    [ $# -ge 1 ] || usage
    require_env
    do_post "$1"
    ;;
  upload)
    shift
    [ $# -ge 2 ] || usage
    require_env
    do_upload "$@"
    ;;
  upload_chunked)
    shift
    [ $# -ge 2 ] || usage
    require_env
    do_upload_chunked "$@"
    ;;
  download_small)
    shift
    [ $# -ge 3 ] || usage
    require_env
    do_download_small "$@"
    ;;
  list_assets)
    shift
    [ $# -ge 1 ] || usage
    require_env
    do_list_assets "$@"
    ;;
  download_chunked)
    shift
    [ $# -ge 3 ] || usage
    require_env
    do_download_chunked "$@"
    ;;
  *)
    usage
    ;;
esac
