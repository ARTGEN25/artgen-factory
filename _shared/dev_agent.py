#!/usr/bin/env python3
"""ARTGEN DEV_BRIDGE Side A — local agent for a GitHub runner.

Pure Python 3 stdlib. Three duties:

  1. Delta sync   : /manifest + /sync (gzipped tar) keep a work dir in step
                    without ever shipping the whole project again.
  2. Auth         : every endpoint (including /ws and 404s) needs
                    `Authorization: Bearer <token>` checked with
                    hmac.compare_digest.
  3. Live shell   : /ws upgrades to RFC 6455 and attaches /bin/bash -l to a
                    PTY, so a laptop terminal behaves like a local shell.

Only 127.0.0.1 is bound; the public path is Cloudflare -> runner loopback.
"""

import argparse
import base64
import fcntl
import hashlib
import hmac
import io
import json
import os
import pty
import select
import signal
import socket
import struct
import sys
import tarfile
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".next", "dist"}
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MANIFEST_LIMIT = 8 * 1024 * 1024
SYNC_LIMIT = 256 * 1024 * 1024
DECOMPRESS_LIMIT = 512 * 1024 * 1024
MAX_FRAME = 1_000_000
PING_SECONDS = 20

WORK_DIR = ""
TOKEN = ""


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_rel(name):
    """Return a safe POSIX relative path, or None if it would escape."""
    if not isinstance(name, str):
        return None
    raw = name.replace("\\", "/")
    if raw.startswith("/"):
        return None
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def safe_join(root, rel):
    norm = normalize_rel(rel)
    if norm is None:
        return None
    target = os.path.join(root, *norm.split("/"))
    real = os.path.realpath(target)
    root_real = os.path.realpath(root)
    if real != root_real and not real.startswith(root_real + os.sep):
        return None
    return target


def scan_files(root):
    found = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if normalize_rel(rel) is None:
                continue
            found[rel] = full
    return found


def extract_targz(raw, root):
    """Extract gzipped tar bytes safely. Returns (count, error_or_None)."""
    try:
        tar = tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz")
    except Exception as exc:  # noqa: BLE001 - report, never crash the server
        return 0, "not a gzipped tar: %s" % exc

    count = 0
    total = 0
    try:
        for member in tar:
            target = safe_join(root, member.name)
            if target is None:
                tar.close()
                return 0, "unsafe path in archive: %s" % member.name
            if member.issym() or member.islnk():
                continue  # never materialise links
            if member.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            if not member.isfile():
                continue
            if member.size > DECOMPRESS_LIMIT:
                tar.close()
                return 0, "archive member too large: %s" % member.name
            total += member.size
            if total > DECOMPRESS_LIMIT:
                tar.close()
                return 0, "archive expands beyond limit"
            src = tar.extractfile(member)
            if src is None:
                continue
            data = src.read()
            os.makedirs(os.path.dirname(target) or root, exist_ok=True)
            fd = os.open(target, os.O_WRONLY | os.O_TRUNC | os.O_CREAT, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            mode = 0o755 if (member.mode & 0o111) else 0o644
            try:
                os.chmod(target, mode)
            except OSError:
                pass
            count += 1
    finally:
        try:
            tar.close()
        except Exception:  # noqa: BLE001
            pass
    return count, None


def set_winsize(fd, rows, cols):
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        pass


def _recv_exact(rfile, n):
    data = b""
    while len(data) < n:
        chunk = rfile.read(n - len(data))
        if not chunk:
            raise ConnectionError("socket closed")
        data += chunk
    return data


def ws_recv_frame(rfile):
    b1, b2 = _recv_exact(rfile, 2)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack(">H", _recv_exact(rfile, 2))[0]
    elif length == 127:
        length = struct.unpack(">Q", _recv_exact(rfile, 8))[0]
    if length > MAX_FRAME:
        raise ConnectionError("frame too large")
    mask = _recv_exact(rfile, 4) if masked else None
    payload = _recv_exact(rfile, length) if length else b""
    if mask:
        payload = bytes(payload[i] ^ mask[i % 4] for i in range(len(payload)))
    return opcode, payload


def ws_send(conn, lock, opcode, payload):
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    size = len(payload)
    if size < 126:
        head = bytes([0x80 | opcode, size])
    elif size < 65536:
        head = bytes([0x80 | opcode, 126]) + struct.pack(">H", size)
    else:
        head = bytes([0x80 | opcode, 127]) + struct.pack(">Q", size)
    with lock:
        conn.sendall(head + payload)


# --------------------------------------------------------------------------- #
# HTTP handler
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "artgen-dev-agent/1.0"
    sys_version = ""

    # -- plumbing ---------------------------------------------------------- #
    def log_message(self, fmt, *args):
        sys.stderr.write("[dev_agent] %s\n" % (fmt % args))

    def _send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _authorized(self):
        supplied = self.headers.get("Authorization") or ""
        expected = "Bearer " + TOKEN
        ok = False
        try:
            ok = hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))
        except Exception:  # noqa: BLE001 - non-ascii header is simply wrong
            ok = False
        if not ok:
            self._send_json(401, {"ok": False, "error": "unauthorized"})
        return ok

    def _read_body(self, limit):
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            size = 0
        if size <= 0:
            return b""
        if size > limit:
            self._send_json(413, {"ok": False, "error": "body too large", "limit": limit})
            return None
        data = self.rfile.read(size)
        if len(data) != size:
            self._send_json(400, {"ok": False, "error": "truncated body"})
            return None
        return data

    # -- routes ------------------------------------------------------------ #
    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler contract
        if not self._authorized():
            return
        route = urlsplit(self.path).path
        if route == "/health":
            return self._send_json(200, {"ok": True, "work_dir": WORK_DIR})
        if route == "/ws":
            return self._handle_ws()
        return self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):  # noqa: N802
        if not self._authorized():
            return
        route = urlsplit(self.path).path
        if route == "/manifest":
            return self._handle_manifest()
        if route == "/sync":
            return self._handle_sync()
        return self._send_json(404, {"ok": False, "error": "not found"})

    # -- manifest ---------------------------------------------------------- #
    def _handle_manifest(self):
        raw = self._read_body(MANIFEST_LIMIT)
        if raw is None:
            return
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return self._send_json(400, {"ok": False, "error": "invalid json"})
        files = data.get("files")
        if not isinstance(files, dict):
            return self._send_json(400, {"ok": False, "error": "files object required"})

        wanted = {}
        for rel, digest in files.items():
            norm = normalize_rel(rel)
            if norm is None:
                # A path that would escape the work dir is an attack (or a bug):
                # fail loudly instead of silently pretending the file is gone.
                return self._send_json(400, {"ok": False,
                                             "error": "invalid path: %r" % rel})
            wanted[norm] = str(digest).strip().lower()

        local = scan_files(WORK_DIR)
        need = []
        for rel, digest in wanted.items():
            full = local.get(rel)
            if full is None or sha256_file(full) != digest:
                need.append(rel)

        deleted = 0
        for rel, full in local.items():
            if rel in wanted:
                continue
            target = safe_join(WORK_DIR, rel)
            if target is None or not os.path.isfile(target):
                continue
            try:
                os.remove(target)
                deleted += 1
            except OSError:
                pass

        return self._send_json(200, {"need": sorted(need), "deleted": deleted})

    # -- sync -------------------------------------------------------------- #
    def _handle_sync(self):
        raw = self._read_body(SYNC_LIMIT)
        if raw is None:
            return
        count, error = extract_targz(raw, WORK_DIR)
        if error:
            return self._send_json(400, {"ok": False, "error": error})
        return self._send_json(200, {"ok": True, "files_updated": count})

    # -- websocket + pty --------------------------------------------------- #
    def _handle_ws(self):
        key = self.headers.get("Sec-WebSocket-Key")
        upgrade = (self.headers.get("Upgrade") or "").lower()
        if upgrade != "websocket" or not key:
            return self._send_json(400, {"ok": False, "error": "websocket upgrade required"})

        accept = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True
        self._run_pty(self.connection, self.rfile)

    def _run_pty(self, conn, rfile):
        master_fd = None
        child = None
        stop = threading.Event()
        lock = threading.Lock()

        try:
            child, master_fd = pty.fork()
            if child == 0:
                # The agent runs as a background job of the runner step, so POSIX
                # hands it SIGINT/SIGQUIT set to SIG_IGN. A shell started with an
                # ignored SIGINT must not reset it, and neither may its children:
                # that makes Ctrl+C (0x03) a no-op forever in the web terminal.
                # Restore the defaults here, before bash replaces the image.
                for _sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGTSTP,
                             signal.SIGTTOU, signal.SIGTTIN, signal.SIGHUP):
                    try:
                        signal.signal(_sig, signal.SIG_DFL)
                    except (OSError, ValueError):
                        pass
                try:
                    os.chdir(WORK_DIR)
                    os.environ["TERM"] = "xterm-256color"
                    os.environ["COLUMNS"] = "120"
                    os.environ["LINES"] = "40"
                    os.execv("/bin/bash", ["/bin/bash", "-l"])
                finally:
                    os._exit(127)

            set_winsize(master_fd, 40, 120)

            def pump_pty():
                while not stop.is_set():
                    try:
                        chunk = os.read(master_fd, 8192)
                    except OSError:
                        break
                    if not chunk:
                        break
                    try:
                        ws_send(conn, lock, 0x1, chunk)
                    except OSError:
                        break
                stop.set()

            threading.Thread(target=pump_pty, daemon=True).start()

            # bash/readline installs terminal modes with TCSAFLUSH right after
            # exec; input that lands before that is silently discarded by the
            # kernel. Let the shell settle so an eager client's first keystrokes
            # are not swallowed.
            time.sleep(0.35)

            def handle(payload):
                text = payload.decode("utf-8", "replace")
                try:
                    msg = json.loads(text)
                except Exception:  # noqa: BLE001 - raw keystrokes are valid input
                    os.write(master_fd, payload)
                    return
                if not isinstance(msg, dict):
                    os.write(master_fd, payload)
                    return
                kind = str(msg.get("type") or "")
                if kind == "input":
                    data = msg.get("data", "")
                    if isinstance(data, str) and data:
                        os.write(master_fd, data.encode("utf-8"))
                elif kind == "resize":
                    try:
                        rows = int(msg.get("rows") or 0)
                        cols = int(msg.get("cols") or 0)
                    except (TypeError, ValueError):
                        return
                    if rows > 0 and cols > 0:
                        set_winsize(master_fd, rows, cols)
                elif kind == "ping":
                    ws_send(conn, lock, 0x1, b'{"type":"pong"}')

            last_ping = time.time()
            while not stop.is_set():
                try:
                    ready, _, _ = select.select([conn], [], [], 1.0)
                except (OSError, ValueError):
                    break
                if ready:
                    try:
                        opcode, payload = ws_recv_frame(rfile)
                    except (ConnectionError, OSError, ValueError):
                        break
                    if opcode == 0x8:          # close
                        break
                    if opcode == 0x9:          # ping
                        try:
                            ws_send(conn, lock, 0xA, payload)
                        except OSError:
                            break
                        continue
                    if opcode == 0xA:          # pong
                        continue
                    if opcode in (0x0, 0x1, 0x2):
                        try:
                            handle(payload)
                        except OSError:
                            break
                if time.time() - last_ping >= PING_SECONDS:
                    try:
                        ws_send(conn, lock, 0x9, b"keepalive")
                    except OSError:
                        break
                    last_ping = time.time()
        finally:
            stop.set()
            if child:
                try:
                    os.killpg(os.getpgid(child), signal.SIGKILL)
                except OSError:
                    try:
                        os.kill(child, signal.SIGKILL)
                    except OSError:
                        pass
                try:
                    os.waitpid(child, 0)
                except OSError:
                    pass
            if master_fd is not None:
                try:
                    os.close(master_fd)
                except OSError:
                    pass
            try:
                conn.close()
            except OSError:
                pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    parser = argparse.ArgumentParser(description="ARTGEN DEV_BRIDGE Side A agent")
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=2222)
    args = parser.parse_args()

    global WORK_DIR, TOKEN

    WORK_DIR = os.path.realpath(os.path.expanduser(args.work_dir))
    os.makedirs(WORK_DIR, exist_ok=True)

    try:
        with open(os.path.expanduser(args.token_file), "r", encoding="utf-8") as fh:
            TOKEN = fh.read().strip()
    except OSError as exc:
        sys.stderr.write("[dev_agent] cannot read token file: %s\n" % exc)
        return 2
    if not TOKEN:
        sys.stderr.write("[dev_agent] token file is empty\n")
        return 2

    server = Server((args.host, args.port), Handler)
    sys.stderr.write("[dev_agent] listening on %s:%d work_dir=%s\n"
                     % (args.host, args.port, WORK_DIR))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
