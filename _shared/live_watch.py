#!/usr/bin/env python3
"""_shared/live_watch.py — read-only log tail server for Batch B2 Phase 3a.

Runs on the GitHub Actions runner behind a quick tunnel. The Brain stores an
attach pointer in ARTGEN_LIVE_WATCH (never V2_SESSION); Side-B `watch16` and
the tunnel poll this helper:

    GET /health                 -> liveness only
    GET /status                 -> log name/size/update time (no content)
    GET /tail?lines=120         -> last N redacted log lines

Every endpoint requires the `x-artgen-watch-token` header. There is NO write,
PTY, command or upload path: this server can only read one log file.

    python3 _shared/live_watch.py --log /tmp/artgen_run.log --port 8765
    WATCH_TOKEN=<random> python3 _shared/live_watch.py --log ...

The token is never printed or logged. Output lines are scrubbed for common
credential shapes (query token=, ghp_/github_pat_, AIza, Bearer, basic-auth
URLs, x-artgen-token) before they leave the runner.
"""

import argparse
import hmac
import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MAX_TAIL_BYTES = 512 * 1024
MAX_LINES = 500
DEFAULT_LINES = 120

_SCRUB_RULES = [
    (re.compile(r"(?i)([?&;]?token=)[^&\s'\"<>]+"), r"\1***"),
    (re.compile(r"(?i)(x-artgen-token\s*[:=]\s*)\S+"), r"\1***"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+"), r"\1***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{6,}"), r"\1***"),
    (re.compile(r"\bghp_[A-Za-z0-9_]{6,}\b"), "ghp_***"),
    (re.compile(r"\bgh[ousr]_[A-Za-z0-9_]{12,}\b"), "gh*_***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]+"), "github_pat_***"),
    (re.compile(r"AIza[0-9A-Za-z_\-]{8,}"), "AIza***"),
    (re.compile(r"(?i)(api[_-]?key=)[^&\s'\"<>]+"), r"\1***"),
    (re.compile(r"(https?://)[^/\s@]+:[^/\s@]+@"), r"\1***@"),
]


def scrub(text):
    out = str(text or "")
    for pattern, repl in _SCRUB_RULES:
        out = pattern.sub(repl, out)
    return out


def tail_lines(path, limit):
    """Return the last `limit` lines of `path`, capped memory-wise."""
    limit = max(1, min(int(limit or DEFAULT_LINES), MAX_LINES))
    if not path or not os.path.isfile(path):
        return [], False
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > MAX_TAIL_BYTES:
                fh.seek(size - MAX_TAIL_BYTES)
            raw = fh.read()
    except OSError:
        return [], False
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    return lines[-limit:], True


def log_meta(path):
    try:
        st = os.stat(path)
        exists = True
        size = int(st.st_size)
        updated = int(st.st_mtime * 1000)
    except OSError:
        exists = False
        size = 0
        updated = 0
    return {
        "status": "ok",
        "service": "artgen-live-watch",
        "log": os.path.basename(path or ""),
        "exists": exists,
        "size": size,
        "updated_at_ms": updated,
        "server_time_ms": int(time.time() * 1000),
    }


def make_handler(log_path, token):
    class Handler(BaseHTTPRequestHandler):
        server_version = "artgen-live-watch/1.0"

        def log_message(self, fmt, *args):
            # Never echo request paths/queries (token lives in a header, but a
            # malformed client could still put data in the URL).
            return

        def _send(self, code, obj):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _authorized(self):
            supplied = self.headers.get("x-artgen-watch-token", "")
            try:
                return bool(supplied) and hmac.compare_digest(
                    supplied.encode("utf-8"), token.encode("utf-8"))
            except Exception:
                return False

        def do_GET(self):
            if not self._authorized():
                self._send(401, {"status": "error", "error": "unauthorized"})
                return
            parsed = urlparse(self.path)
            path = parsed.path or ""
            if path == "/health":
                self._send(200, {"status": "ok", "service": "artgen-live-watch"})
                return
            if path == "/status":
                self._send(200, log_meta(log_path))
                return
            if path == "/tail":
                qs = parse_qs(parsed.query or "")
                raw = (qs.get("lines") or [str(DEFAULT_LINES)])[0]
                try:
                    want = int(raw)
                except Exception:
                    want = DEFAULT_LINES
                lines, exists = tail_lines(log_path, want)
                self._send(200, {
                    "status": "ok",
                    "log": os.path.basename(log_path or ""),
                    "exists": exists,
                    "count": len(lines),
                    "lines": [scrub(ln) for ln in lines],
                })
                return
            self._send(404, {"status": "error", "error": "not_found"})

        def _method_not_allowed(self):
            self._send(405, {"status": "error", "error": "method_not_allowed"})

        do_POST = _method_not_allowed
        do_PUT = _method_not_allowed
        do_PATCH = _method_not_allowed
        do_DELETE = _method_not_allowed

    return Handler


class Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main(argv=None):
    ap = argparse.ArgumentParser(description="read-only redacted log tail server")
    ap.add_argument("--log", required=True, help="log file to serve (read-only)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--token", default="")
    args = ap.parse_args(argv)

    token = (args.token or os.environ.get("WATCH_TOKEN") or "").strip()
    if not token:
        print("LIVE_WATCH_ERROR: WATCH_TOKEN (or --token) is required", file=sys.stderr)
        return 2
    if len(token) < 12:
        print("LIVE_WATCH_ERROR: WATCH_TOKEN too short", file=sys.stderr)
        return 2

    log_path = os.path.abspath(args.log)
    server = Server((args.host, int(args.port)), make_handler(log_path, token))
    print("LIVE_WATCH_READY host=%s port=%s log=%s" % (
        args.host, args.port, os.path.basename(log_path)), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
