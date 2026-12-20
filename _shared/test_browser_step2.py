#!/usr/bin/env python3
"""Deterministic tests for Step 2 (7b Pause-and-Take-Control).

No Chrome, no live Brain/Vercel/LLM calls: loopback control-plane + a local
mock Brain callback + a local mock Drive upload endpoint only.

Covers:
  * unvisited-domain HARD_PAUSE and explicit POST /cp/pause block EVERY agent
    POST /cp/action with 423 / {status: paused, code: CP_PAUSED}
  * POST /cp/pause human vs policy transitions (HUMAN_TAKEOVER / PAUSED_HARD)
  * POST /cp/resume allow_current_domain=true persists the domain in
    visited_domains.json and unblocks the agent
  * audit.jsonl shows POLICY_PAUSE / HUMAN_PAUSE -> HUMAN_RESUME
  * /tmp/takeover.flag + /tmp/takeover.done backwards compatibility
  * chrome_ui.py POST /cp_pause + /cp_resume proxy, status banner fields and
    non-blocking browser_save.sh --snapshot trigger
  * browser_save.sh --snapshot ignores SingletonLock and produces a valid
    encrypted archive without caches
  * static wiring for workflow/watchdog TTL and skill pause-poll instructions
"""

import asyncio
import glob
import hashlib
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

import aiohttp

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PY = sys.executable
sys.path.insert(0, str(HERE))


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _clean_env():
    env = dict(os.environ)
    for key in ("APPS_SCRIPT_URL", "APPS_SCRIPT_TOKEN", "CP_SNAPSHOT_HOOK",
                "CP_URL", "CONTROL_PLANE_URL", "VERCEL_URL"):
        env.pop(key, None)
    return env


def _req(url, token=None, stream_token=None, method="GET", body=None):
    headers = {}
    if token is not None:
        headers["x-artgen-cp-token"] = token
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    else:
        data = None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {"raw": raw}
            return resp.status, parsed
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return err.code, parsed


class _MockHTTP:
    """Tiny loopback mock: Brain callback events + Drive resumable chunks."""

    def __init__(self):
        self.events = []
        self.uploaded = bytearray()
        self.lock = threading.Lock()
        self.port = 0
        self.server = None
        self.thread = None

    def start(self):
        mock = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _json(self, status, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                with mock.lock:
                    mock.events.append({
                        "event_type": payload.get("event_type"),
                        "payload": payload,
                        "token_header": self.headers.get("x-artgen-token"),
                    })
                if payload.get("event_type") == "REQUEST_DRIVE_URL":
                    url = "http://127.0.0.1:%d/upload?upload_id=test" % mock.port
                    self._json(200, {"status": "success", "upload_url": url,
                                     "file_id": "snap-init"})
                else:
                    self._json(200, {"status": "success"})

            def do_PUT(self):
                length = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(length)
                with mock.lock:
                    mock.uploaded.extend(data)
                self._json(200, {"id": "snap-file-1"})

            def log_message(self, fmt, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


def _start_cp(base_dir, extra_env=None):
    token = "cp-step2-token-0123456789abcdef"  # not a secret
    token_file = base_dir / "cp.token"
    token_file.write_text(token + "\n", encoding="utf-8")
    os.chmod(token_file, 0o600)
    session_file = base_dir / "cp_session.json"
    session_file.write_text(json.dumps({
        "task_id": "STEP2TASK",
        "run_id": "run-step2-1",
        "profile_name": "work",
        "session_mode": "co-pilot",
        "allowed_domains": ["example.com"],
        "paused": False,
        "ttl_sec": 20400,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }), encoding="utf-8")
    os.chmod(session_file, 0o600)
    policy_dir = base_dir / "policy"
    audit_base = base_dir / "audits"
    audit_base.mkdir(exist_ok=True)
    port = _free_port()
    env = _clean_env()
    env.update({
        "CP_TOKEN_FILE": str(token_file),
        "CP_SESSION_FILE": str(session_file),
        "DOMAIN_POLICY_DIR": str(policy_dir),
        "BROWSER_AUDIT_BASE": str(audit_base),
        "CP_TAKEOVER_FLAG_FILE": str(base_dir / "takeover.flag"),
        "CP_TAKEOVER_DONE_FILE": str(base_dir / "takeover.done"),
    })
    if extra_env:
        env.update(extra_env)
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
    if not ready.startswith("CONTROL_PLANE_READY"):
        raise AssertionError((ready, proc.stderr.read()[:500]))
    return {
        "proc": proc,
        "base": "http://127.0.0.1:%d" % port,
        "token": token,
        "token_file": token_file,
        "session_file": session_file,
        "policy_dir": policy_dir,
        "audit_base": audit_base,
        "flag": base_dir / "takeover.flag",
        "done": base_dir / "takeover.done",
    }


def _stop_proc(proc):
    if proc is None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=4)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=4)


def test_pause_state_machine_and_resume_trust():
    tmp = Path(tempfile.mkdtemp(prefix="step2_cp_"))
    cp = None
    mock = _MockHTTP().start()
    try:
        marker = tmp / "snapshot_hook.txt"
        cp = _start_cp(tmp, extra_env={
            "APPS_SCRIPT_URL": "http://127.0.0.1:%d/exec" % mock.port,
            "APPS_SCRIPT_TOKEN": "mock-apps-token",  # not a secret (local mock)
            "CP_SNAPSHOT_HOOK": "printf '%%s' resume >> %s" % marker,
        })
        base, token = cp["base"], cp["token"]

        status, state = _req(base + "/cp/state", token=token)
        assert status == 200 and state["state"] == "RUNNING", state
        assert state["session"]["paused"] is False, state
        assert state["active_session_count"] == 1, state

        # Synthetic unvisited-domain HARD_PAUSE -> policy pause.
        secret_url = "https://login.example.test/signin?token=TOP_SECRET"
        status, body = _req(base + "/cp/action", token=token, method="POST",
                            body={"action": "navigate", "url": secret_url})
        assert status == 409, (status, body)
        assert body["status"] == "hard_pause", body
        assert body["code"] == "UNVISITED_DOMAIN", body
        assert body["paused"] is True and body["paused_by"] == "policy", body
        assert body["state"] == "PAUSED_HARD", body
        assert "TOP_SECRET" not in json.dumps(body), body
        sess = json.loads(cp["session_file"].read_text(encoding="utf-8"))
        assert sess["paused"] is True and sess["paused_by"] == "policy", sess
        assert sess["pause_reason"] == "UNVISITED_DOMAIN", sess
        assert "TOP_SECRET" not in json.dumps(sess), sess

        # Enforced lock: EVERY POST /cp/action is refused while paused.
        for act in ({"action": "read_dom"},
                    {"action": "navigate", "url": "https://example.com/"},
                    {"action": "bogus"}):
            status, body = _req(base + "/cp/action", token=token,
                                method="POST", body=act)
            assert status == 423, (act, status, body)
            assert body["status"] == "paused", body
            assert body["code"] == "CP_PAUSED", body
            assert body["pause_reason"] == "UNVISITED_DOMAIN", body
            assert body["paused_by"] == "policy", body
            assert body["state"] == "PAUSED_HARD", body

        # Human takeover overrides to HUMAN_TAKEOVER, logs HUMAN_PAUSE.
        status, body = _req(base + "/cp/pause", token=token, method="POST",
                            body={"reason": "CAPTCHA login", "paused_by": "human"})
        assert status == 200 and body["state"] == "HUMAN_TAKEOVER", body
        assert body["paused"] is True and body["paused_by"] == "human", body
        assert cp["flag"].is_file() and not cp["done"].exists()
        status, body = _req(base + "/cp/action", token=token, method="POST",
                            body={"action": "click", "selector": "#go"})
        assert status == 423 and body["code"] == "CP_PAUSED", (status, body)
        assert body["state"] == "HUMAN_TAKEOVER", body
        assert body["paused_by"] == "human", body
        assert body["pause_reason"] == "CAPTCHA login", body

        # Human resume with allow_current_domain=true persists the current
        # hostname into visited_domains.json and unblocks the agent.
        status, body = _req(base + "/cp/resume", token=token, method="POST",
                            body={"allow_current_domain": True, "note": "human solved"})
        assert status == 200, (status, body)
        assert body["state"] == "RUNNING" and body["paused"] is False, body
        assert body["trusted_domain"] == "login.example.test", body
        assert body["snapshot_hook"] is True, body
        assert marker.is_file() and marker.read_text() == "resume", marker
        assert cp["done"].is_file() and not cp["flag"].exists(), "flag/done sync"
        visited_file = cp["policy_dir"] / "work" / "visited_domains.json"
        assert visited_file.is_file(), visited_file
        assert stat.S_IMODE(visited_file.stat().st_mode) == 0o600
        visited = json.loads(visited_file.read_text(encoding="utf-8"))
        assert "login.example.test" in visited["visited_domains"], visited
        sess = json.loads(cp["session_file"].read_text(encoding="utf-8"))
        assert sess["paused"] is False, sess
        assert "pause_reason" not in sess and "paused_by" not in sess, sess

        # Agent retry on the same URL is now policy ALLOW (CDP absent -> 502,
        # never 423); the pause gate is fully lifted.
        status, body = _req(base + "/cp/action", token=token, method="POST",
                            body={"action": "navigate", "url": secret_url})
        assert status == 502, (status, body)
        assert body["decision"] == "ALLOW" and body["host"] == "login.example.test", body
        assert "TOP_SECRET" not in json.dumps(body), body

        # Explicit policy pause endpoint -> PAUSED_HARD + POLICY_PAUSE audit.
        status, body = _req(base + "/cp/pause", token=token, method="POST",
                            body={"reason": "policy limit", "paused_by": "policy"})
        assert status == 200 and body["state"] == "PAUSED_HARD", body
        assert body["paused_by"] == "policy", body
        status, body = _req(base + "/cp/action", token=token, method="POST",
                            body={"action": "read_dom"})
        assert status == 423 and body["state"] == "PAUSED_HARD", (status, body)
        status, body = _req(base + "/cp/resume", token=token, method="POST",
                            body={"allow_current_domain": False})
        assert status == 200 and body["state"] == "RUNNING", body
        assert body["trusted_domain"] == "", body

        # Backwards-compatible file flags still force/enforce the pause gate.
        cp["done"].unlink(missing_ok=True)
        cp["flag"].touch()
        status, state = _req(base + "/cp/state", token=token)
        assert status == 200 and state["session"]["paused"] is True, state
        assert state["session"]["state"] == "HUMAN_TAKEOVER", state
        status, body = _req(base + "/cp/action", token=token, method="POST",
                            body={"action": "read_dom"})
        assert status == 423 and body["code"] == "CP_PAUSED", (status, body)
        cp["done"].touch()
        status, body = _req(base + "/cp/action", token=token, method="POST",
                            body={"action": "read_dom"})
        assert status == 502, (status, body)

        # Audit sequence + active session count remains 1.
        audit_path = cp["audit_base"] / "browser_audit_STEP2TASK" / "audit.jsonl"
        entries = [json.loads(ln) for ln in audit_path.read_text().splitlines() if ln.strip()]
        events = [e.get("event") or e.get("code") for e in entries]
        assert "POLICY_PAUSE" in events and "HUMAN_PAUSE" in events, events
        assert "HUMAN_RESUME" in events, events
        first_resume = next(i for i, e in enumerate(entries)
                            if e.get("event") == "HUMAN_RESUME")
        assert any(e.get("event") == "POLICY_PAUSE" for e in entries[:first_resume])
        assert any(e.get("event") == "HUMAN_PAUSE" for e in entries[:first_resume])
        assert audit_path.read_text().find("TOP_SECRET") == -1
        status, state = _req(base + "/cp/state", token=token)
        assert state["active_session_count"] == 1, state

        # Brain notifications were best-effort POSTed (SESSION_PAUSED/RESUMED).
        with mock.lock:
            brain_events = [e for e in mock.events
                            if e["event_type"] in ("SESSION_PAUSED", "SESSION_RESUMED")]
        assert any(e["event_type"] == "SESSION_PAUSED" for e in brain_events), brain_events
        assert any(e["event_type"] == "SESSION_RESUMED" for e in brain_events), brain_events
        paused_ev = next(e for e in brain_events if e["event_type"] == "SESSION_PAUSED")
        assert paused_ev["payload"]["task_id"] == "STEP2TASK", paused_ev
        assert paused_ev["payload"]["run_id"] == "run-step2-1", paused_ev
        resumed_ev = next(e for e in brain_events if e["event_type"] == "SESSION_RESUMED")
        assert resumed_ev["payload"]["paused"] is False, resumed_ev
    finally:
        _stop_proc(cp["proc"] if cp else None)
        mock.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_chrome_ui_cp_proxy_and_snapshot_trigger():
    tmp = Path(tempfile.mkdtemp(prefix="step2_ui_"))
    cp = None
    ui_proc = None
    try:
        cp = _start_cp(tmp)
        stream_token = "streamtoken12345"
        stream_file = tmp / "stream.token"
        stream_file.write_text(stream_token, encoding="utf-8")
        os.chmod(stream_file, 0o600)
        snapshot_marker = tmp / "snapshot_calls.txt"
        save_stub = tmp / "browser_save_stub.sh"
        save_stub.write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' \"$*\" >> \"$SNAPSHOT_MARKER\"\n"
            "exit 0\n", encoding="utf-8")
        os.chmod(save_stub, 0o755)
        ui_port = _free_port()
        env = _clean_env()
        env.update({
            "LISTEN_HOST": "127.0.0.1",
            "LISTEN_PORT": str(ui_port),
            "CDP_PORT": str(_free_port()),
            "STREAM_TOKEN_FILE": str(stream_file),
            "AI_STATE_FILE": str(tmp / "ai_state.txt"),
            "CP_SESSION_FILE": str(cp["session_file"]),
            "CP_TOKEN_FILE": str(cp["token_file"]),
            "CP_URL": cp["base"],
            "BROWSER_AUDIT_BASE": str(cp["audit_base"]),
            "BROWSER_SAVE_SCRIPT": str(save_stub),
            "SNAPSHOT_MARKER": str(snapshot_marker),
        })
        ui_proc = subprocess.Popen(
            [PY, str(HERE / "chrome_ui.py")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
        )
        ui_base = "http://127.0.0.1:%d" % ui_port
        ok = False
        for _ in range(60):
            try:
                status, _ = _req(ui_base + "/health")
                if status == 200:
                    ok = True
                    break
            except Exception:
                pass
            time.sleep(0.2)
        assert ok, "chrome_ui health did not come up"
        status, _ = _req(ui_base + "/stream.js")
        assert status == 200
        status, _ = _req(ui_base + "/cp_status?t=" + stream_token)
        assert status == 200
        status, _ = _req(ui_base + "/cp_status")
        assert status == 403
        status, _ = _req(ui_base + "/cp_pause", method="POST",
                         body={"reason": "x"})
        assert status == 403
        status, _ = _req(ui_base + "/cp_resume", method="POST",
                         body={"allow_current_domain": True})
        assert status == 403

        status, body = _req(ui_base + "/cp_pause?t=" + stream_token, method="POST",
                            body={"reason": "CAPTCHA login",
                                  "current_url": "https://captcha.example.test/challenge?x=SECRET"})
        assert status == 200, (status, body)
        assert body["state"] == "HUMAN_TAKEOVER" and body["paused"] is True, body
        assert body["paused_by"] == "human", body
        assert "SECRET" not in json.dumps(body), body

        status, st = _req(ui_base + "/cp_status?t=" + stream_token)
        assert status == 200, (status, st)
        assert st["state"] == "HUMAN_TAKEOVER", st
        assert st["session"]["state"] == "HUMAN_TAKEOVER", st
        assert st["pause_reason"] == "CAPTCHA login", st
        assert st["current_domain"] == "captcha.example.test", st
        assert st["session"]["paused"] is True, st
        assert "allowed_domains" in st and "audit" in st, st

        status, body = _req(ui_base + "/cp_resume?t=" + stream_token, method="POST",
                            body={"allow_current_domain": True, "note": "solved"})
        assert status == 200, (status, body)
        assert body["state"] == "RUNNING" and body["paused"] is False, body
        assert body["trusted_domain"] == "captcha.example.test", body
        visited_file = cp["policy_dir"] / "work" / "visited_domains.json"
        visited = json.loads(visited_file.read_text(encoding="utf-8"))
        assert "captcha.example.test" in visited["visited_domains"], visited
        # Non-blocking snapshot hook fired with --snapshot.
        found = False
        for _ in range(30):
            if snapshot_marker.is_file() and "--snapshot" in snapshot_marker.read_text():
                found = True
                break
            time.sleep(0.1)
        assert found, "browser_save.sh --snapshot was not triggered on resume"
        status, st = _req(ui_base + "/cp_status?t=" + stream_token)
        assert status == 200 and st["state"] == "RUNNING", st
        assert st["session"]["paused"] is False, st
    finally:
        _stop_proc(ui_proc)
        _stop_proc(cp["proc"] if cp else None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_chrome_ui_stream_routes_ws_cleanup_and_js_syntax():
    """Real loopback HTTP + WebSocket contract for the bundled stream UI.

    Proves GET /?t=, /stream.js, /cp_status?t=, /cp_proposal?t= (auth enforced),
    WS /ws?t= connect/disconnect/reconnect, client-count cleanup (no
    CancelledError leak) and valid JS syntax for stream.js + inline scripts.
    """
    tmp = Path(tempfile.mkdtemp(prefix="step2_stream_"))
    cp = None
    ui_proc = None
    try:
        cp = _start_cp(tmp)
        stream_token = "streamtoken12345"
        stream_file = tmp / "stream.token"
        stream_file.write_text(stream_token, encoding="utf-8")
        os.chmod(stream_file, 0o600)
        ui_port = _free_port()
        env = _clean_env()
        env.update({
            "LISTEN_HOST": "127.0.0.1",
            "LISTEN_PORT": str(ui_port),
            "CDP_PORT": str(_free_port()),
            "STREAM_TOKEN_FILE": str(stream_file),
            "AI_STATE_FILE": str(tmp / "ai_state.txt"),
            "CP_SESSION_FILE": str(cp["session_file"]),
            "CP_TOKEN_FILE": str(cp["token_file"]),
            "CP_URL": cp["base"],
            "BROWSER_AUDIT_BASE": str(cp["audit_base"]),
        })
        ui_log = tmp / "chrome_ui.log"
        log_fh = open(ui_log, "w", encoding="utf-8")
        ui_proc = subprocess.Popen(
            [PY, str(HERE / "chrome_ui.py")],
            stdout=log_fh, stderr=subprocess.STDOUT, env=env,
        )
        ui_base = "http://127.0.0.1:%d" % ui_port
        ok = False
        for _ in range(60):
            try:
                status, _ = _req(ui_base + "/health")
                if status == 200:
                    ok = True
                    break
            except Exception:
                pass
            time.sleep(0.2)
        assert ok, "chrome_ui health did not come up"

        # Auth + real HTTP routes.
        status, _ = _req(ui_base + "/")
        assert status == 403, status
        status, page = _req(ui_base + "/?t=" + stream_token)
        assert status == 200 and "raw" in page, (status, page)
        html = page["raw"]
        assert "cp_mode" in html and "cp_card" in html, html[:200]
        assert '<script src="/stream.js"></script>' in html, html[-200:]
        status, _ = _req(ui_base + "/stream.js")
        # public secret-free JS
        assert status == 200
        status, js_body = _req(ui_base + "/stream.js")
        assert status == 200 and "new WebSocket" in js_body.get("raw", ""), status
        status, _ = _req(ui_base + "/cp_status")
        assert status == 403, status
        status, st = _req(ui_base + "/cp_status?t=" + stream_token)
        assert status == 200 and st["session_mode"] == "co-pilot", (status, st)
        assert "example.com" in st.get("allowed_domains", []), st
        status, _ = _req(ui_base + "/cp_proposal")
        assert status == 403, status
        status, prop = _req(ui_base + "/cp_proposal?t=" + stream_token)
        assert status == 200 and prop["proposal_pending"] is False, (status, prop)
        assert prop["session_mode"] == "co-pilot", prop

        async def ws_checks():
            async with aiohttp.ClientSession() as sess:
                try:
                    await sess.ws_connect(ui_base + "/ws?t=wrongtoken")
                    raise AssertionError("unauthorized ws must fail")
                except aiohttp.WSServerHandshakeError as err:
                    assert err.status == 403, err.status

                async def health_clients():
                    async with sess.get(ui_base + "/health") as r:
                        data = await r.json()
                    return int(data.get("clients") or 0)

                async def wait_clients(expected):
                    for _ in range(50):
                        if await health_clients() == expected:
                            return
                        await asyncio.sleep(0.1)
                    raise AssertionError("clients never reached %d (got %d)" % (
                        expected, await health_clients()))

                ws1 = await sess.ws_connect(ui_base + "/ws?t=" + stream_token)
                first = await ws1.receive(timeout=5)
                assert first.type == aiohttp.WSMsgType.TEXT, first.type
                state_msg = json.loads(first.data)
                assert state_msg["type"] == "state", state_msg
                await wait_clients(1)

                ws2 = await sess.ws_connect(ui_base + "/ws?t=" + stream_token)
                await ws2.receive(timeout=5)
                await wait_clients(2)

                # Malformed / unknown commands must not kill the WS handler.
                await ws1.send_str("not json")
                await ws1.send_str('{"cmd":"unknown_cmd"}')
                follow = await ws1.receive(timeout=4)
                assert follow.type in (aiohttp.WSMsgType.TEXT,
                                       aiohttp.WSMsgType.BINARY), follow.type

                await ws1.close()
                await wait_clients(1)
                await ws2.close()
                await wait_clients(0)

                ws3 = await sess.ws_connect(ui_base + "/ws?t=" + stream_token)
                await ws3.receive(timeout=5)
                await wait_clients(1)
                await ws3.close()
                await wait_clients(0)

        asyncio.run(ws_checks())

        time.sleep(0.2)
        logs = ui_log.read_text(encoding="utf-8", errors="replace")
        assert "client connected total=1" in logs, logs
        assert "client gone total=1" in logs, logs
        assert "client gone total=0" in logs, logs
        assert "Traceback" not in logs, logs

        # JS syntax: stream.js + any extracted inline <script> bodies.
        node = shutil.which("node")
        assert node, "node is required for JS syntax checks"
        js_path = HERE / "chrome_ui_web" / "stream.js"
        res = subprocess.run([node, "--check", str(js_path)],
                             capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr
        inline = re.findall(
            r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
            html, re.IGNORECASE | re.DOTALL)
        for idx, body in enumerate(inline):
            if not body.strip():
                continue
            inline_path = tmp / ("inline_%d.js" % idx)
            inline_path.write_text(body, encoding="utf-8")
            res = subprocess.run([node, "--check", str(inline_path)],
                                 capture_output=True, text=True, timeout=30)
            assert res.returncode == 0, res.stderr
    finally:
        _stop_proc(ui_proc)
        _stop_proc(cp["proc"] if cp else None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_browser_save_snapshot():
    tmp = Path(tempfile.mkdtemp(prefix="step2_save_"))
    mock = _MockHTTP().start()
    try:
        src = tmp / "chrome-profile"
        (src / "Default").mkdir(parents=True)
        (src / "Default" / "Preferences").write_text(
            json.dumps({"profile": {"name": "snap"}}), encoding="utf-8")
        (src / "Default" / "Cookies").write_bytes(b"cookie-db-bytes")
        (src / "Local State").write_text("{}", encoding="utf-8")
        # Broken SingletonLock symlink like a live Chrome profile + caches.
        os.symlink("hostname-12345", src / "SingletonLock")
        (src / "SingletonCookie").write_text("123", encoding="utf-8")
        cache_dir = src / "Default" / "Cache"
        cache_dir.mkdir(parents=True)
        (cache_dir / "data_0").write_bytes(b"x" * 2048)
        code_cache = src / "Default" / "Code Cache"
        code_cache.mkdir(parents=True)
        (code_cache / "js").write_text("cached", encoding="utf-8")
        ready = tmp / "browser_ready"
        ready.write_text("2026-12-19T00:00:00Z\n", encoding="utf-8")
        token = "snapshot-apps-token"  # local mock only
        out_enc = tmp / "uploaded.enc"
        env = _clean_env()
        env.update({
            "BROWSER_PROFILE_DIR": str(src),
            "BROWSER_READY_FILE": str(ready),
            "PROFILE_NAME": "work",
            "APPS_SCRIPT_URL": "http://127.0.0.1:%d/exec" % mock.port,
            "APPS_SCRIPT_TOKEN": token,
            "TASK_ID": "SNAPTASK",
            "GITHUB_RUN_ID": "9999",
            "HOME": str(tmp),
        })
        proc = subprocess.run(
            ["bash", str(HERE / "browser_save.sh"), "--snapshot"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60,
        )
        output = proc.stdout + proc.stderr
        assert proc.returncode == 0, output
        assert "PROFILE_SNAPSHOT_SAVED" in proc.stdout, output
        assert token not in proc.stdout, output
        assert len(mock.uploaded) > 0, "nothing uploaded"
        with mock.lock:
            events = [e["event_type"] for e in mock.events]
        assert "REQUEST_DRIVE_URL" in events, events
        # Decrypt and inspect archive: profile state present, locks/caches gone.
        out_enc.write_bytes(bytes(mock.uploaded))
        plain = tmp / "uploaded.tar.gz"
        dec = subprocess.run(
            ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2",
             "-pass", "env:APPS_SCRIPT_TOKEN", "-in", str(out_enc), "-out", str(plain)],
            env=env, capture_output=True, text=True, timeout=20,
        )
        assert dec.returncode == 0, dec.stderr
        with tarfile.open(plain, "r:gz") as tar:
            names = tar.getnames()
            prefs = tar.extractfile("./Default/Preferences")
            if prefs is None:
                prefs = tar.extractfile("Default/Preferences")
            assert prefs is not None and b"snap" in prefs.read(), names
            cookies = tar.extractfile("./Default/Cookies")
            if cookies is None:
                cookies = tar.extractfile("Default/Cookies")
            assert cookies is not None and cookies.read() == b"cookie-db-bytes", names
            assert not any("Singleton" in n for n in names), names
            assert not any(("Cache" in n or "Code Cache" in n) for n in names), names
        # No leftover staging dirs.
        assert not glob.glob("/tmp/artgen_prof_snap.*"), glob.glob("/tmp/artgen_prof_snap.*")
    finally:
        mock.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def test_static_contracts():
    cp = (HERE / "control_plane.py").read_text(encoding="utf-8")
    ui = (HERE / "chrome_ui.py").read_text(encoding="utf-8")
    html = (HERE / "chrome_ui_web" / "index.html").read_text(encoding="utf-8")
    js = (HERE / "chrome_ui_web" / "stream.js").read_text(encoding="utf-8")
    save = (HERE / "browser_save.sh").read_text(encoding="utf-8")
    boot = (HERE / "browser_boot.sh").read_text(encoding="utf-8")
    watchdog = (HERE / "watchdog.sh").read_text(encoding="utf-8")
    wf = (ROOT / ".github" / "workflows" / "browser-live.yml").read_text(encoding="utf-8")
    skill = (ROOT / ".opencode" / "skills" / "browser-agent" / "SKILL.md").read_text(
        encoding="utf-8")

    # control plane state machine + endpoints + audit labels.
    for token in ("RUNNING", "PAUSED_HARD", "HUMAN_TAKEOVER", "CP_PAUSED",
                  "/cp/pause", "/cp/resume", "HUMAN_PAUSE", "POLICY_PAUSE",
                  "HUMAN_RESUME", "record_visit",
                  "takeover.flag", "takeover.done"):
        assert token in cp, token
    assert "visited_domains" in cp and "423" in cp
    assert '"/cp/pause"' in cp and '"/cp/resume"' in cp
    assert "int(os.environ.get(\"BROWSER_SESSION_TTL\") or 20400)" in boot

    # chrome_ui token-protected proxies + status + snapshot trigger.
    for token in ("/cp_pause", "/cp_resume", "browser_save.sh", "--snapshot",
                  "HUMAN_TAKEOVER", "PAUSED_HARD", "RUNNING", "current_domain",
                  "pause_reason"):
        assert token in ui, token
    assert 'paused_by": "human"' in ui

    # UI banner + buttons + preserved old buttons/commands.
    for label in ("Pause / Take Control", "Resume &amp; Trust Domain", "Resume Only",
                  "cp_state", "cp_reason", "cp_domain", "cp_pause",
                  "cp_resume_trust", "cp_resume_only"):
        assert label in html, label
    for old in ('id="ai"', 'id="resume"', 'id="save"', 'id="stop"'):
        assert old in html, old
    for cmd in ("ai_start", "ai_resume", "save_cookies", "stop", "/cp_pause",
                "/cp_resume", "allow_current_domain"):
        assert cmd in js, cmd

    # live-safe snapshot + bounded watchdog TTL + skill instructions.
    assert "--snapshot" in save and "Singleton*" in save and "Cache*" in save
    assert "Code Cache" in save and "upload_chunked browser_profiles" in save
    assert "mktemp -d /tmp/artgen_prof_snap" in save
    assert "ttl_sec" in watchdog and "20400" in watchdog and "HUMAN_TAKEOVER" in watchdog
    assert re.search(r"watchdog\.sh 20400 \"\$RUN_ID\"", wf), "workflow watchdog TTL"
    assert "CP_PAUSED" in skill and "GET /cp/state" in skill
    assert "paused === false" in skill and "run_id" in skill
    assert "/cp/pause" in skill and "/cp/resume" in skill

    # Manual intent gating + stream/WS cleanup/reconnect contracts.
    assert "id: bootstrap" in wf and "MANUAL_INTENT" in wf
    assert "steps.bootstrap.outputs.manual_intent" in wf
    assert "inputs.prompt != 'manual'" not in wf and "inputs.prompt == 'manual'" not in wf
    assert "async def ws_handler" in ui and "asyncio.CancelledError" in ui
    assert "streamer.clients.discard(client)" in ui
    assert "retryTimer" in js and "connectGen" in js
    sup = (HERE / "supervisor.sh").read_text(encoding="utf-8")
    for token in ("session_mode", "allowed_domains", "/tmp/cp_session.json"):
        assert token in sup, token


def main():
    tests = [
        ("pause state machine + resume trust", test_pause_state_machine_and_resume_trust),
        ("chrome_ui cp proxy + snapshot trigger", test_chrome_ui_cp_proxy_and_snapshot_trigger),
        ("chrome_ui stream routes + WS cleanup + JS syntax", test_chrome_ui_stream_routes_ws_cleanup_and_js_syntax),
        ("browser_save --snapshot", test_browser_save_snapshot),
        ("static contracts", test_static_contracts),
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception as exc:
            failed += 1
            print("FAIL %s: %r" % (name, exc))
    print("\nRESULT pass=%d fail=%d" % (len(tests) - failed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
