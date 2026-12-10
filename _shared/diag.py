#!/usr/bin/env python3
"""_shared/diag.py — structured, secret-free failure diagnostics.

One small stdlib-only helper shared by every factory script and workflow. It
owns two jobs:

1. A stable error taxonomy so a failure can be tagged instead of guessed:
   OK, ERR_RATE_LIMIT, ERR_AUTH, ERR_DEPS, ERR_BUILD, ERR_QA, ERR_GPU_QUOTA,
   ERR_TIMEOUT, ERR_DRIVE, ERR_UNKNOWN.
2. A single machine-readable file, /tmp/artgen_diag.json, that the workflow
   can read at the end and paste into TASK_RESULT as ``[CODE=...]``.

The file is merged, never clobbered: supervisor.sh already writes session keys
(mode, status, heals, ...) into it and they must survive.

CLI
    diag.py classify [path]                 # print the code for a log/stdin
    diag.py set --code C --stage S [--model M] [--attempts N] [--detail D]
    diag.py ok --stage S [--model M] [--attempts N]
    diag.py tag [--default ERR_UNKNOWN]     # print "[CODE=...]" or nothing
    diag.py show                            # pretty-print the current file

Safety: every detail string is passed through sanitize(), which strips ANSI,
URLs, tokens/keys and long opaque identifiers, then truncates to 200 chars.
"""

import json
import os
import re
import sys
import time

DIAG_PATH = os.environ.get("ARTGEN_DIAG_PATH", "/tmp/artgen_diag.json")
MAX_DETAIL = 200
MAX_HISTORY = 10

CODES = (
    "OK",
    "ERR_RATE_LIMIT",
    "ERR_AUTH",
    "ERR_DEPS",
    "ERR_BUILD",
    "ERR_QA",
    "ERR_GPU_QUOTA",
    "ERR_TIMEOUT",
    "ERR_DRIVE",
    "ERR_UNKNOWN",
)

# Ordered: the first matching bucket wins. Provider/quota problems must be
# detected before the generic "quota"/"timeout" words inside their messages.
RULES = (
    ("ERR_RATE_LIMIT", (
        r"\b429\b",
        r"resource[_ ]exhausted",
        r"rate[_ ]?limit",
        r"too many requests",
        r"overloaded",
        r"quota exceeded.*per minute",
    )),
    ("ERR_AUTH", (
        r"\b401\b",
        r"\b403\b",
        r"api[ _-]?key[ _-]?invalid",
        r"invalid api key",
        r"permission[_ ]denied",
        r"unauthenticated",
        r"invalid[_ ]grant",
        r"authenticationerror",
        r"no credentials",
    )),
    ("ERR_GPU_QUOTA", (
        r"gpu[_ -]?quota",
        r"no gpu",
        r"cuda out of memory",
        r"nvidia-smi.*(fail|error)",
        r"t4.*(unavailable|quota)",
        r"colab.*quota",
    )),
    ("ERR_TIMEOUT", (
        r"timed out",
        r"timeout",
        r"deadline exceeded",
        r"exit=124",
        r"operation was canceled",
    )),
    ("ERR_DRIVE", (
        r"drive[_ -]?(upload|error|quota|api)",
        r"upload_url",
        r"download_error",
        r"list_error",
        r"drive\.google\.com",
        r"apps_script.*(error|failed)",
    )),
    ("ERR_DEPS", (
        r"npm err!",
        r"npm error",
        r"\beresolve\b",
        r"pip(3)? install",
        r"modulenotfounderror",
        r"cannot find module",
        r"no matching distribution",
        r"pnpm.*(err|failed)",
    )),
    ("ERR_BUILD", (
        r"\btsc\b",
        r"error ts\d+",
        r"assembledebug",
        r"build failed",
        r"compilation failed",
        r"unresolved reference",
        r"gradle.*(failed|error)",
        r"vite build.*(error|failed)",
        r"remotion.*render.*(error|failed)",
    )),
    ("ERR_QA", (
        r"qa_verify",
        r"qa_report",
        r"playwright",
        r"expect_canvas",
        r"console error",
        r"page error",
        r"net::err_",
    )),
)

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
URL_RE = re.compile(r"https?://[^\s\"'<>)]+")
TOKEN_KV_RE = re.compile(
    r"(?i)\b(token|api[_-]?key|authorization|secret|password|pin)\b"
    r"\s*[=:]\s*[^\s,;]+"
)
BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]+")
SK_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")
LONG_OPAQUE_RE = re.compile(r"\b[A-Za-z0-9_\-]{32,}\b")


# --------------------------------------------------------------------------- #
# classification / sanitising
# --------------------------------------------------------------------------- #
def classify_error(text):
    """Map free-form failure text to one taxonomy code."""
    blob = (text or "").lower()
    if not blob.strip():
        return "ERR_UNKNOWN"
    for code, patterns in RULES:
        for pat in patterns:
            if re.search(pat, blob):
                return code
    return "ERR_UNKNOWN"


def sanitize(text, limit=MAX_DETAIL):
    """Return a short, secret-free one-liner safe for logs and the ledger."""
    out = ANSI_RE.sub("", str(text or ""))
    out = URL_RE.sub("<url>", out)
    out = BEARER_RE.sub("Bearer <redacted>", out)
    out = SK_RE.sub("<redacted>", out)
    out = TOKEN_KV_RE.sub(lambda m: "%s=<redacted>" % m.group(1), out)
    out = LONG_OPAQUE_RE.sub("<redacted>", out)
    out = re.sub(r"\s+", " ", out).strip()
    if len(out) > limit:
        out = out[: max(0, limit - 3)].rstrip() + "..."
    return out


def tail_text(path, limit_bytes=16000):
    """Read the end of a log file, tolerating binary junk."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > limit_bytes:
                fh.seek(size - limit_bytes)
            raw = fh.read()
    except OSError:
        return ""
    return raw.decode("utf-8", "replace")


def wanted_code(text, rc):
    """Classify a run: success, or the best code for its output."""
    if rc == 0:
        return "OK"
    return classify_error(text)


# --------------------------------------------------------------------------- #
# diag file
# --------------------------------------------------------------------------- #
def read_diag(path=DIAG_PATH):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_diag(code, stage="", model_used="", attempts=0, detail="", ok=None,
               path=DIAG_PATH, extra=None):
    """Merge one diagnostic record into the shared file."""
    data = read_diag(path)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    code = code if code in CODES else "ERR_UNKNOWN"
    if ok is None:
        ok = code == "OK"

    entry = {
        "at": now,
        "ok": bool(ok),
        "code": code,
        "stage": sanitize(stage, 60),
        "model_used": sanitize(model_used, 80),
        "attempts": int(attempts or 0),
    }

    data.update({
        "ok": bool(ok),
        "code": code,
        "stage": sanitize(stage, 60),
        "model_used": sanitize(model_used, 80),
        "attempts": int(attempts or 0),
        "detail": sanitize(detail),
        "updated_at": now,
        "tool": "diag.py",
    })
    if isinstance(extra, dict):
        for key, val in extra.items():
            if isinstance(val, (str, int, float, bool)) or val is None:
                data[key] = sanitize(val, 120) if isinstance(val, str) else val

    history = data.get("history")
    if not isinstance(history, list):
        history = []
    history.append(entry)
    data["history"] = history[-MAX_HISTORY:]

    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except OSError as exc:
        print("diag: cannot write %s (%s)" % (path, exc), file=sys.stderr)
        return 1
    return 0


def current_code(path=DIAG_PATH):
    return str(read_diag(path).get("code") or "")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _pop(argv, flag, default=""):
    if flag in argv:
        i = argv.index(flag)
        try:
            val = argv[i + 1]
        except IndexError:
            val = default
        del argv[i:i + 2]
        return val
    return default


def main(argv):
    args = list(argv[1:])
    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0

    cmd = args.pop(0)

    if cmd == "classify":
        source = args[0] if args else ""
        text = tail_text(source) if source else sys.stdin.read()
        print(classify_error(text))
        return 0

    if cmd in ("set", "ok"):
        code = "OK" if cmd == "ok" else _pop(args, "--code", "ERR_UNKNOWN").upper()
        if code not in CODES:
            code = "ERR_UNKNOWN"
        stage = _pop(args, "--stage")
        model = _pop(args, "--model")
        attempts = _pop(args, "--attempts", "0")
        detail = _pop(args, "--detail")
        try:
            attempts_i = int(attempts or 0)
        except ValueError:
            attempts_i = 0
        ok = code == "OK"
        rc = write_diag(code, stage=stage, model_used=model, attempts=attempts_i,
                        detail=detail, ok=ok)
        print("diag: code=%s stage=%s attempts=%d" % (code, sanitize(stage, 60), attempts_i))
        return rc

    if cmd == "tag":
        default = _pop(args, "--default", "")
        code = current_code()
        if code and code != "OK":
            print("[CODE=%s]" % code)
            return 0
        if default:
            print("[CODE=%s]" % default)
        return 0

    if cmd == "show":
        print(json.dumps(read_diag(), indent=2, sort_keys=True))
        return 0

    print("diag.py: unknown command %r" % cmd, file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:  # diagnostics must never break a build
        print("diag.py warning: %s" % exc, file=sys.stderr)
        sys.exit(0)
