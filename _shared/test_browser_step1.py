#!/usr/bin/env python3
"""Deterministic tests for Step 1 (Browser Control-Plane MVP: 7a/7c/7e).

No network beyond loopback, no Chrome, no live Brain/LLM calls.

Covers:
  * domain_policy.py : schemes, about:blank, allowlist, persisted per-profile
                       visited state, HARD_PAUSE for unknown domains
  * control_plane.py : bearer auth, /cp/state, /cp/audit, /cp/allow_domain,
                       /cp/action policy decisions + local JSONL audit,
                       pack_audit() tarball/summary and CLI summary
  * callback.sh      : upload_chunked resumable Content-Range slices >2.5MB
                       against a local mock Drive endpoint, masking + cleanup
  * static contracts : browser_boot/save/chrome_ui/workflow wiring
"""

import glob
import http.server
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PY = sys.executable
sys.path.insert(0, str(HERE))

import control_plane  # noqa: E402
from domain_policy import DomainPolicy, normalize_domain  # noqa: E402


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_domain_policy():
    tmp = tempfile.mkdtemp(prefix="dp_test_")
    try:
        policy = DomainPolicy("work", tmp, allowed_domains="Example.com, *.org")
        assert normalize_domain("https://user:pass@Example.com:8443/a?b=1") == "example.com"
        assert normalize_domain("*.Org") == "*.org"

        for url in ("file:///etc/passwd", "chrome://settings",
                    "javascript:alert(1)", "data:text/html,hi",
                    "ftp://example.com/x", "view-source:https://example.com"):
            res = policy.evaluate(url)
            assert res["decision"] == "BLOCK", (url, res)
            assert res["code"] == "BLOCKED_SCHEME", (url, res)

        res = policy.evaluate("about:blank")
        assert res["decision"] == "ALLOW" and res["code"] == "ABOUT_BLANK", res
        assert policy.evaluate("about:blank#frag")["decision"] == "ALLOW"

        res = policy.evaluate("https://example.com/path?token=SECRET")
        assert res["decision"] == "ALLOW" and res["code"] == "ALLOWLISTED", res
        assert res["host"] == "example.com"
        assert "SECRET" not in json.dumps(res), res
        # wildcard subdomain
        res = policy.evaluate("https://cdn.foo.org/app.js")
        assert res["decision"] == "ALLOW" and res["code"] == "ALLOWLISTED", res

        unknown = policy.evaluate("https://evil.test/steal")
        assert unknown["decision"] == "HARD_PAUSE", unknown
        assert unknown["code"] == "UNVISITED_DOMAIN", unknown

        state_file = Path(tmp) / "work" / "visited_domains.json"
        assert state_file.is_file(), state_file
        mode = stat.S_IMODE(state_file.stat().st_mode)
        assert mode == 0o600, oct(mode)
        persisted = json.loads(state_file.read_text(encoding="utf-8"))
        assert "example.com" in persisted["visited_domains"]
        assert "example.com" in persisted["allowed_domains"]

        # Per-profile isolation + known visited host works without allowlist.
        other = DomainPolicy("blogger", tmp)
        assert other.evaluate("https://news.test/a")["decision"] == "HARD_PAUSE"
        other.record_visit("https://news.test/a")
        reloaded = DomainPolicy("blogger", tmp)
        res = reloaded.evaluate("https://news.test/another")
        assert res["decision"] == "ALLOW" and res["code"] == "VISITED", res

        fresh = DomainPolicy("fresh", tmp)
        assert fresh.evaluate("https://news.test/a")["code"] == "UNVISITED_DOMAIN"
        assert not (Path(tmp) / "fresh" / "visited_domains.json").exists()

        # Explicit allow_domain persists and immediately allows navigation.
        reloaded.allow_domain("New.Test")
        res = reloaded.evaluate("https://sub.new.test/page")
        assert res["decision"] == "ALLOW", res
        again = DomainPolicy("blogger", tmp)
        assert "new.test" in again.allowed_domains
        assert "news.test" in again.visited_domains
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _cp_request(base, path, token=None, method="GET", body=None):
    headers = {}
    if token is not None:
        headers["x-artgen-cp-token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw[:120]}
        return err.code, parsed


def test_control_plane():
    tmp = tempfile.mkdtemp(prefix="cp_test_")
    proc = None
    try:
        base_dir = Path(tmp)
        token = "cp-test-token-0123456789abcdef"  # not a secret
        token_file = base_dir / "cp.token"
        token_file.write_text(token + "\n", encoding="utf-8")
        os.chmod(token_file, 0o600)
        session_file = base_dir / "cp_session.json"
        session_file.write_text(json.dumps({
            "task_id": "CPTASK",
            "run_id": "r-77",
            "profile_name": "work",
            "session_mode": "co-pilot",
            "allowed_domains": ["example.com"],
            "paused": False,
            "started_at": "2026-12-19T00:00:00Z",
        }), encoding="utf-8")
        policy_dir = base_dir / "policy"
        audit_base = base_dir / "audits"
        audit_base.mkdir()
        port = _free_port()
        env = dict(os.environ)
        env.update({
            "CP_TOKEN_FILE": str(token_file),
            "CP_SESSION_FILE": str(session_file),
            "DOMAIN_POLICY_DIR": str(policy_dir),
            "BROWSER_AUDIT_BASE": str(audit_base),
            "CP_TAKEOVER_FLAG_FILE": str(base_dir / "takeover.flag"),
            "CP_TAKEOVER_DONE_FILE": str(base_dir / "takeover.done"),
        })
        env.pop("APPS_SCRIPT_URL", None)
        env.pop("APPS_SCRIPT_TOKEN", None)
        proc = subprocess.Popen(
            [PY, str(HERE / "control_plane.py"), "serve",
             "--host", "127.0.0.1", "--port", str(port),
             "--token-file", str(token_file),
             "--session-file", str(session_file),
             "--policy-dir", str(policy_dir),
             "--audit-base", str(audit_base),
             "--cdp-url", "http://127.0.0.1:%d" % _free_port()],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        ready = proc.stdout.readline().strip()
        assert ready.startswith("CONTROL_PLANE_READY"), (ready, proc.stderr.read()[:500])
        base = "http://127.0.0.1:%d" % port

        status, body = _cp_request(base, "/cp/state")
        assert status == 401 and body.get("error") == "unauthorized", (status, body)
        status, body = _cp_request(base, "/cp/state", token="wrong")
        assert status == 401, (status, body)

        status, state = _cp_request(base, "/cp/state", token=token)
        assert status == 200 and state["status"] == "ok", (status, state)
        sess = state["session"]
        assert sess["task_id"] == "CPTASK" and sess["profile_name"] == "work", sess
        assert sess["session_mode"] == "co-pilot" and sess["paused"] is False, sess
        assert "example.com" in sess["allowed_domains"], sess
        assert state["audit"]["entries"] == 0, state
        assert token not in json.dumps(state), state

        # Unknown domain -> HARD_PAUSE and flips paused in session file.
        status, body = _cp_request(base, "/cp/action", token=token, method="POST",
                                   body={"action": "navigate", "url": "https://unknown.test/x"})
        assert status == 409, (status, body)
        assert body["status"] == "hard_pause" and body["decision"] == "HARD_PAUSE", body
        assert body["code"] == "UNVISITED_DOMAIN" and body["host"] == "unknown.test", body
        assert body["paused"] is True, body
        status, state = _cp_request(base, "/cp/state", token=token)
        assert state["session"]["paused"] is True, state

        # Step 2 enforced pause gate: while paused every action is refused.
        status, body = _cp_request(base, "/cp/action", token=token, method="POST",
                                   body={"action": "read_dom"})
        assert status == 423 and body.get("code") == "CP_PAUSED", (status, body)

        # Human resume clears the policy pause so Step 1 policy checks still run.
        status, body = _cp_request(base, "/cp/resume", token=token, method="POST",
                                   body={"allow_current_domain": False})
        assert status == 200 and body.get("paused") is False, (status, body)

        # Blocked scheme.
        status, body = _cp_request(base, "/cp/action", token=token, method="POST",
                                   body={"action": "navigate", "url": "file:///etc/passwd"})
        assert status == 403 and body["status"] == "blocked", (status, body)
        assert body["code"] == "BLOCKED_SCHEME", body

        # Invalid action / missing url.
        status, body = _cp_request(base, "/cp/action", token=token, method="POST",
                                   body={"action": "eval_js"})
        assert status == 400 and body["error"] == "invalid action", (status, body)
        status, body = _cp_request(base, "/cp/action", token=token, method="POST",
                                   body={"action": "navigate"})
        assert status == 400 and body["error"] == "url required", (status, body)

        # Human allow_domain resolves the pause and persists.
        status, body = _cp_request(base, "/cp/allow_domain", token=token, method="POST",
                                   body={"domain": "Allowed.Test"})
        assert status == 200 and body["status"] == "ok", (status, body)
        assert "allowed.test" in body["allowed_domains"], body
        assert body["paused"] is False, body
        status, body = _cp_request(base, "/cp/allow_domain", token=token, method="POST",
                                   body={"domain": "bad domain!!"})
        assert status == 400 and body["error"] == "invalid domain", (status, body)

        # Allowed navigation reaches the policy ALLOW path; no Chrome -> CDP 502.
        status, body = _cp_request(base, "/cp/action", token=token, method="POST",
                                   body={"action": "navigate", "url": "https://allowed.test/page?t=SECRET"})
        assert status == 502, (status, body)
        assert body["decision"] == "ALLOW" and body["host"] == "allowed.test", body
        assert "SECRET" not in json.dumps(body), body
        assert body["error"] == "cdp_unavailable", body

        status, body = _cp_request(base, "/cp/action", token=token, method="POST",
                                   body={"action": "read_dom"})
        assert status == 502 and body["error"] == "cdp_unavailable", (status, body)

        status, audit = _cp_request(base, "/cp/audit?limit=2", token=token)
        assert status == 200 and audit["status"] == "ok", (status, audit)
        assert audit["count"] == 2 and audit["total"] >= 5, audit
        entries = audit["entries"]
        assert any(e.get("action") == "read_dom" for e in entries), entries
        assert "SECRET" not in json.dumps(audit), audit

        status, audit_all = _cp_request(base, "/cp/audit?limit=100", token=token)
        assert any(e.get("code") == "UNVISITED_DOMAIN" for e in audit_all["entries"])
        assert any(e.get("action") == "allow_domain" for e in audit_all["entries"])

        audit_dir = audit_base / "browser_audit_CPTASK"
        jsonl = audit_dir / "audit.jsonl"
        assert jsonl.is_file() and len(jsonl.read_text(encoding="utf-8").splitlines()) >= 5
        assert stat.S_IMODE(jsonl.stat().st_mode) == 0o600

        out_tar = base_dir / "CPTASK_browser_audit.tar.gz"
        packed = control_plane.pack_audit(str(out_tar), audit_dir=str(audit_dir),
                                          policy_dir=str(policy_dir))
        assert packed["status"] == "ok" and packed["task_id"] == "CPTASK", packed
        assert packed["profile_name"] == "work", packed
        assert "unknown.test" in packed["blocked_domains"], packed
        assert "allowed.test" in packed["visited_domains"], packed
        assert out_tar.is_file() and out_tar.stat().st_size > 0
        assert stat.S_IMODE(out_tar.stat().st_mode) == 0o600
        with tarfile.open(out_tar, "r:gz") as tar:
            names = tar.getnames()
            assert "audit.jsonl" in names and "summary.json" in names and "meta.json" in names, names
            summary = json.loads(tar.extractfile("summary.json").read().decode("utf-8"))
            assert summary["task_id"] == "CPTASK" and summary["profile_name"] == "work", summary
            assert summary["actions"] == packed["actions"], summary
            assert summary["summary"].startswith("actions="), summary

        # CLI summary + pack default naming from session file.
        res = subprocess.run(
            [PY, str(HERE / "control_plane.py"), "summary", str(audit_dir),
             "--policy-dir", str(policy_dir)],
            capture_output=True, text=True, timeout=15,
        )
        assert res.returncode == 0, res.stderr
        cli_summary = json.loads(res.stdout)
        assert cli_summary["task_id"] == "CPTASK", cli_summary
        assert "allowed.test" in cli_summary["visited_domains"], cli_summary

        default_out = audit_base / "CPTASK_browser_audit.tar.gz"
        res = subprocess.run(
            [PY, str(HERE / "control_plane.py"), "pack",
             "--session-file", str(session_file),
             "--audit-base", str(audit_base),
             "--policy-dir", str(policy_dir)],
            capture_output=True, text=True, timeout=15,
        )
        assert res.returncode == 0, res.stderr
        cli_pack = json.loads(res.stdout)
        assert cli_pack["out_tar"] == str(default_out), cli_pack
        assert default_out.is_file(), default_out
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=4)
        shutil.rmtree(tmp, ignore_errors=True)


class _UploadMock:
    def __init__(self):
        self.requests = []
        self.chunks = []
        self.expected = 0
        self.received = bytearray()
        self.total = None
        self.lock = threading.Lock()


def _upload_handler(state, port_holder):
    class Handler(http.server.BaseHTTPRequestHandler):
        def _send_json(self, status, obj, extra_headers=None):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                payload = {}
            with state.lock:
                state.requests.append({
                    "path": self.path,
                    "event_type": payload.get("event_type"),
                    "token_header": self.headers.get("x-artgen-token"),
                })
            if payload.get("event_type") == "REQUEST_DRIVE_URL":
                url = "http://127.0.0.1:%d/resumable/up1?upload_id=UPLOAD_SECRET_XYZ" % port_holder[0]
                self._send_json(200, {"status": "success", "upload_url": url,
                                      "file_id": "file-init-1"})
            elif payload.get("event_type") == "REGISTER_ARTIFACT":
                self._send_json(200, {"status": "success"})
            else:
                self._send_json(200, {"status": "success"})

        def do_PUT(self):
            length = int(self.headers.get("Content-Length") or 0)
            data = self.rfile.read(length)
            crange = self.headers.get("Content-Range") or ""
            match = re.match(r"^bytes (\d+)-(\d+)/(\d+)$", crange)
            if not match:
                self._send_json(400, {"error": "bad content-range"})
                return
            start, end, total = int(match.group(1)), int(match.group(2)), int(match.group(3))
            with state.lock:
                if start != state.expected:
                    self._send_json(400, {"error": "out-of-order chunk"})
                    return
                if len(data) != end - start + 1:
                    self._send_json(400, {"error": "chunk length mismatch"})
                    return
                state.chunks.append((start, end, total, len(data)))
                state.received.extend(data)
                state.expected = end + 1
                state.total = total
                done = state.expected >= total
            if done:
                self._send_json(200, {"id": "file-chunked-9"})
            else:
                self.send_response(308)
                self.send_header("Range", "bytes=0-%d" % end)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, fmt, *args):
            pass

    return Handler


def test_upload_chunked():
    tmp = tempfile.mkdtemp(prefix="upc_test_")
    server = None
    try:
        state = _UploadMock()
        port_holder = [0]
        handler = _upload_handler(state, port_holder)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port_holder[0] = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        size = 3_400_000  # > 2.5MB legacy cap -> 3 chunks
        payload = bytes((i * 37 + 11) % 256 for i in range(size))
        src = Path(tmp) / "profile.tar.gz.enc"
        src.write_bytes(payload)

        token = "upload-test-token-123"
        env = dict(os.environ)
        env.update({
            "APPS_SCRIPT_URL": "http://127.0.0.1:%d/exec" % port_holder[0],
            "APPS_SCRIPT_TOKEN": token,
            "TASK_ID": "UP-TASK",
            "GITHUB_RUN_ID": "4242",
        })
        env.pop("VERCEL_URL", None)
        proc = subprocess.run(
            ["bash", str(HERE / "callback.sh"), "upload_chunked", "browser_profiles",
             str(src), "profile_work.tar.gz.enc", "application/octet-stream"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60,
        )
        out = proc.stdout + proc.stderr
        assert proc.returncode == 0, out
        assert "DRIVE_FILE_ID=file-chunked-9" in proc.stdout, out
        assert "DRIVE_UPLOADED: browser_profiles/profile_work.tar.gz.enc (id=file-chunked-9)" in proc.stdout, out
        assert "LEDGER_REGISTERED: browser_profiles/profile_work.tar.gz.enc" in out, out

        # Masking directives legitimately carry the URL; outside those lines no
        # token/upload URL may leak.
        ordinary_lines = [ln for ln in out.splitlines() if not ln.startswith("::add-mask::")]
        ordinary = "\n".join(ordinary_lines)
        assert token not in ordinary, ordinary
        assert "UPLOAD_SECRET_XYZ" not in ordinary, ordinary
        assert "resumable/up1" not in ordinary, ordinary

        assert state.total == size, state.total
        assert bytes(state.received) == payload, "uploaded bytes differ from source"
        assert len(state.chunks) == 3, state.chunks
        assert state.chunks[0][:3] == (0, 1572863, size), state.chunks
        assert state.chunks[1][:3] == (1572864, 3145727, size), state.chunks
        assert state.chunks[2][0] == 3145728 and state.chunks[2][1] == size - 1, state.chunks
        events = [r["event_type"] for r in state.requests]
        assert events.count("REQUEST_DRIVE_URL") == 1, events
        assert "REGISTER_ARTIFACT" in events, events
        assert all(r["token_header"] == token for r in state.requests if r["event_type"]), state.requests
        # Temp files cleaned up.
        assert not glob.glob("/tmp/artgen_upc.*"), glob.glob("/tmp/artgen_upc.*")
        assert not glob.glob("/tmp/artgen_upchunk.*"), glob.glob("/tmp/artgen_upchunk.*")
        assert not glob.glob("/tmp/artgen_upresp.*"), glob.glob("/tmp/artgen_upresp.*")
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_static_contracts():
    boot = (HERE / "browser_boot.sh").read_text(encoding="utf-8")
    save = (HERE / "browser_save.sh").read_text(encoding="utf-8")
    callback = (HERE / "callback.sh").read_text(encoding="utf-8")
    chrome_ui = (HERE / "chrome_ui.py").read_text(encoding="utf-8")
    wf = (ROOT / ".github" / "workflows" / "browser-live.yml").read_text(encoding="utf-8")
    skill = (ROOT / ".opencode" / "skills" / "browser-agent" / "SKILL.md").read_text(encoding="utf-8")

    assert "download_chunked browser_profiles" in boot, "boot must restore profile chunked"
    assert "download_small browser_profiles" not in boot
    assert "control_plane.py" in boot and "/tmp/cp.token" in boot
    assert "x-artgen-cp-token" in boot and "chmod 600 /tmp/cp.token" in boot
    assert "/tmp/cp_session.json" in boot and "CONTROL_PLANE_OK" in boot
    assert "upload_chunked browser_profiles" in save, "save must upload chunked"
    assert "2200 * 1024" not in save and "LIMIT=$((2200" not in save
    assert "over limit" not in save
    assert "do_upload_chunked" in callback and "Content-Range: bytes" in callback
    assert "upload_chunked)" in callback
    assert "/cp_status" in chrome_ui and "cp_session.json" in chrome_ui

    assert re.search(r"^\s{6}session_mode:\s*$", wf, re.M), "workflow input session_mode"
    assert re.search(r"^\s{6}allowed_domains:\s*$", wf, re.M), "workflow input allowed_domains"
    assert "SESSION_MODE_INPUT" in wf and "ALLOWED_DOMAINS_INPUT" in wf
    assert '"session_mode": os.environ.get("SESSION_MODE"' in wf
    assert '"allowed_domains": os.environ.get("ALLOWED_DOMAINS"' in wf
    assert '"event_type": "BROWSER_AUDIT"' in wf
    for key in ("visited_domains", "blocked_domains", "audit_file_id", "audit_url",
                "profile_name", "run_id", "summary", "status"):
        assert ('"%s":' % key) in wf, key
    assert "upload artifacts" in wf and "_browser_audit.tar.gz" in wf
    assert "control_plane.py pack" in wf and "control_plane.pid" in wf
    assert '"event_type": "SESSION_CLOSED"' in wf and '"event_type": "TASK_RESULT"' in wf
    idx_audit = wf.index('"event_type": "BROWSER_AUDIT"')
    idx_closed = wf.index('"event_type": "SESSION_CLOSED"')
    idx_result = wf.index('"event_type": "TASK_RESULT"')
    assert idx_audit < idx_closed < idx_result, "cleanup ordering"
    assert "Control-Plane" in skill and "127.0.0.1:6081" in skill


def main():
    tests = [
        ("domain_policy", test_domain_policy),
        ("control_plane", test_control_plane),
        ("callback upload_chunked", test_upload_chunked),
        ("static contracts", test_static_contracts),
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception as exc:
            failed += 1
            print("FAIL %s: %s" % (name, exc))
    print("\nRESULT pass=%d fail=%d" % (len(tests) - failed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
