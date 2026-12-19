#!/usr/bin/env python3
"""Deterministic tests for Step 3 (Credit Ledger).

No live Browser/LLM calls. Uses the local JSON ledger backend for
pick/consume + the loopback control-plane, plus a loopback mock Brain HTTP
endpoint to prove callback.sh ERR_BUSY retries and GET/upsert forwarding.
"""

import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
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

import cp_ledger  # noqa: E402


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _clean_env():
    env = dict(os.environ)
    for key in ("APPS_SCRIPT_URL", "APPS_SCRIPT_TOKEN", "CP_LEDGER_BACKEND_FILE",
                "CP_SNAPSHOT_HOOK", "CP_URL", "CONTROL_PLANE_URL", "VERCEL_URL"):
        env.pop(key, None)
    return env


def _req(url, token=None, method="GET", body=None):
    headers = {}
    if token is not None:
        headers["x-artgen-cp-token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, json.loads(raw)
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        return err.code, json.loads(raw)


def _seed_backend(path, sites):
    path.write_text(json.dumps({"sites": sites}, indent=2), encoding="utf-8")
    os.chmod(path, 0o600)


# --------------------------- local JSON backend tests ---------------------

def test_local_backend_pick_and_consume():
    tmp = Path(tempfile.mkdtemp(prefix="step3_backend_"))
    old_backend = os.environ.get("CP_LEDGER_BACKEND_FILE")
    try:
        backend = tmp / "ledger.json"
        old_day = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                time.gmtime(time.time() - 36 * 3600))
        _seed_backend(backend, [
            {"site_name": "exhausted", "quota_period": "daily",
             "quota_limit": 1, "quota_used": 1,
             "last_reset_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "last_used_at": "", "status": "EXHAUSTED"},
            {"site_name": "disabled", "quota_period": "daily",
             "quota_limit": 5, "quota_used": 0,
             "last_reset_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "last_used_at": "", "status": "DISABLED"},
            {"site_name": "site-a", "quota_period": "daily",
             "quota_limit": 3, "quota_used": 1,
             "last_reset_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "last_used_at": "", "status": "AVAILABLE"},
            {"site_name": "site-b", "quota_period": "rolling_24h",
             "quota_limit": 5, "quota_used": 0,
             "last_reset_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "last_used_at": "", "status": "AVAILABLE"},
            {"site_name": "site-due", "quota_period": "daily",
             "quota_limit": 2, "quota_used": 2,
             "last_reset_at": old_day,
             "last_used_at": "", "status": "EXHAUSTED"},
        ])
        os.environ["CP_LEDGER_BACKEND_FILE"] = str(backend)

        ledger = cp_ledger.get_ledger()
        assert ledger["status"] == "success" and ledger["action"] == "credit_ledger", ledger
        names = [s["site_name"] for s in ledger["sites"]]
        assert set(names) == {"exhausted", "disabled", "site-a", "site-b", "site-due"}, names
        # Daily due row reset on read.
        due = next(s for s in ledger["sites"] if s["site_name"] == "site-due")
        assert due["quota_used"] == 0 and due["status"] == "AVAILABLE", due
        # Disabled preserved.
        dis = next(s for s in ledger["sites"] if s["site_name"] == "disabled")
        assert dis["status"] == "DISABLED", dis

        filtered = cp_ledger.get_ledger("site-a")
        assert len(filtered["sites"]) == 1 and filtered["sites"][0]["site_name"] == "site-a"

        # Preference order skips EXHAUSTED and DISABLED.
        assert cp_ledger.pick_available_site(
            ["exhausted", "disabled", "site-a"], ledger) == "site-a"
        assert cp_ledger.pick_available_site(["exhausted", "disabled"], ledger) is None
        # No preference -> highest remaining (site-due reset=2, site-b=5, site-a=2).
        assert cp_ledger.pick_available_site(None, ledger) == "site-b"

        # Consume increments until limit, then blocks atomically.
        allowed, info = cp_ledger.consume_credit("site-a", 1)
        assert allowed and info["remaining"] == 1, info
        allowed, info = cp_ledger.consume_credit("site-a", 1)
        assert allowed and info["remaining"] == 0, info
        assert info["site"]["status"] == "EXHAUSTED", info
        allowed, info = cp_ledger.consume_credit("site-a", 1)
        assert not allowed and info["reason"] == "CREDIT_EXHAUSTED", info
        stored = json.loads(backend.read_text(encoding="utf-8"))["sites"]
        a_row = next(s for s in stored if s["site_name"] == "site-a")
        assert a_row["quota_used"] == 3 and a_row["status"] == "EXHAUSTED", a_row
        assert a_row["last_used_at"], a_row

        # Disabled denial does not increment.
        allowed, info = cp_ledger.consume_credit("disabled", 1)
        assert not allowed and info["reason"] == "SITE_DISABLED", info

        # After exhaustion picker skips site-a.
        assert cp_ledger.pick_available_site(["site-a", "site-b"]) == "site-b"

        # Upsert via local backend.
        up = cp_ledger.upsert_credit("new-site", "monthly", 4)
        assert up["status"] == "success" and up["site"]["quota_period"] == "monthly", up
    finally:
        if old_backend is None:
            os.environ.pop("CP_LEDGER_BACKEND_FILE", None)
        else:
            os.environ["CP_LEDGER_BACKEND_FILE"] = old_backend
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------ CP endpoints tests ------------------------

def _start_cp(base_dir, backend_file):
    token = "cp-step3-token-0123456789abcdef"  # not a secret (local test)
    token_file = base_dir / "cp.token"
    token_file.write_text(token + "\n", encoding="utf-8")
    os.chmod(token_file, 0o600)
    session_file = base_dir / "cp_session.json"
    session_file.write_text(json.dumps({
        "task_id": "STEP3TASK",
        "run_id": "run-step3-1",
        "profile_name": "work",
        "session_mode": "autonomous",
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
        "CP_LEDGER_BACKEND_FILE": str(backend_file),
    })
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
        "audit_base": audit_base,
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


def test_cp_credits_auth_and_audit():
    tmp = Path(tempfile.mkdtemp(prefix="step3_cp_"))
    cp = None
    try:
        backend = tmp / "ledger.json"
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _seed_backend(backend, [
            {"site_name": "site1", "quota_period": "daily",
             "quota_limit": 2, "quota_used": 0,
             "last_reset_at": now_iso, "last_used_at": "", "status": "AVAILABLE"},
            {"site_name": "site2", "quota_period": "daily",
             "quota_limit": 3, "quota_used": 0,
             "last_reset_at": now_iso, "last_used_at": "", "status": "DISABLED"},
        ])
        cp = _start_cp(tmp, backend)
        base, token = cp["base"], cp["token"]

        status, _ = _req(base + "/cp/credits")
        assert status == 401, status
        status, _ = _req(base + "/cp/credits", token="wrong")
        assert status == 401, status

        status, body = _req(base + "/cp/credits", token=token)
        assert status == 200 and body["status"] == "ok", (status, body)
        assert len(body["sites"]) == 2, body
        assert body["available"] == ["site1"], body
        assert body["disabled"] == ["site2"], body

        status, body = _req(base + "/cp/credits?site_name=site1", token=token)
        assert status == 200 and [s["site_name"] for s in body["sites"]] == ["site1"], body

        # Consume requires auth and a valid site_name.
        status, body = _req(base + "/cp/consume_credit", method="POST",
                            body={"site_name": "site1"})
        assert status == 401, (status, body)
        status, body = _req(base + "/cp/consume_credit", token=token,
                            method="POST", body={})
        assert status == 400, (status, body)
        status, body = _req(base + "/cp/consume_credit", token=token,
                            method="POST", body={"site_name": "site1", "amount": 0})
        assert status == 400, (status, body)

        status, body = _req(base + "/cp/consume_credit", token=token,
                            method="POST", body={"site_name": "site1", "amount": 1})
        assert status == 200 and body["allowed"] is True, (status, body)
        assert body["event"] == "CREDIT_CONSUMED" and body["remaining"] == 1, body

        status, body = _req(base + "/cp/consume_credit", token=token,
                            method="POST", body={"site_name": "site1"})
        assert status == 200 and body["allowed"] is True, (status, body)
        assert body["remaining"] == 0 and body["site"]["status"] == "EXHAUSTED", body

        status, body = _req(base + "/cp/consume_credit", token=token,
                            method="POST", body={"site_name": "site1"})
        assert status == 409 and body["allowed"] is False, (status, body)
        assert body["event"] == "CREDIT_EXHAUSTED", body
        assert body["reason"] == "CREDIT_EXHAUSTED", body

        status, body = _req(base + "/cp/consume_credit", token=token,
                            method="POST", body={"site_name": "site2"})
        assert status == 409 and body["reason"] == "SITE_DISABLED", (status, body)
        assert body["event"] == "CREDIT_EXHAUSTED", body

        audit_path = cp["audit_base"] / "browser_audit_STEP3TASK" / "audit.jsonl"
        entries = [json.loads(ln) for ln in audit_path.read_text().splitlines() if ln.strip()]
        events = [e.get("event") for e in entries]
        assert events.count("CREDIT_CONSUMED") == 2, events
        assert "CREDIT_EXHAUSTED" in events, events
        assert any(e.get("event") == "CREDIT_EXHAUSTED" and
                   e.get("site_name") == "site2" and
                   e.get("code") == "SITE_DISABLED" for e in entries), entries
        assert token not in audit_path.read_text(), "token must not be audited"

        status, state = _req(base + "/cp/audit?limit=50", token=token)
        assert status == 200 and any(e.get("event") == "CREDIT_CONSUMED"
                                     for e in state["entries"]), state
    finally:
        _stop_proc(cp["proc"] if cp else None)
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------- callback.sh retry + network tests -----------------

class _MockBrain:
    def __init__(self):
        self.requests = []
        self.lock = threading.Lock()
        self.use_count = 0
        self.port = 0
        self.server = None
        self.thread = None

    def start(self):
        mock = self
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        class Handler(http.server.BaseHTTPRequestHandler):
            def _json(self, status, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                from urllib.parse import urlsplit, parse_qs
                q = parse_qs(urlsplit(self.path).query)
                with mock.lock:
                    mock.requests.append({"method": "GET", "query": q,
                                          "token_header": self.headers.get("x-artgen-token")})
                site = (q.get("site_name") or [""])[0]
                sites = [{
                    "site_name": site or "replicate", "quota_period": "daily",
                    "quota_limit": 2, "quota_used": 1, "remaining": 1,
                    "last_reset_at": now_iso, "last_used_at": now_iso,
                    "status": "AVAILABLE",
                }]
                self._json(200, {"status": "success", "action": "credit_ledger",
                                 "sites": sites,
                                 "available": [s["site_name"] for s in sites],
                                 "exhausted": []})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    payload = {}
                with mock.lock:
                    mock.requests.append({"method": "POST", "payload": payload,
                                          "token_header": self.headers.get("x-artgen-token")})
                    ev = str(payload.get("event_type") or "")
                    if ev == "CREDIT_LEDGER_USE":
                        mock.use_count += 1
                        attempt = mock.use_count
                    else:
                        attempt = 0
                if attempt == 1:
                    return self._json(200, {"status": "error", "retryable": True,
                                            "code": "ERR_BUSY", "message": "Busy"})
                if str(payload.get("event_type") or "") == "CREDIT_LEDGER_USE":
                    return self._json(200, {
                        "status": "success", "event": "CREDIT_LEDGER_USE",
                        "allowed": True, "reason": "", "remaining": 1,
                        "site": {"site_name": payload.get("site_name"),
                                 "quota_limit": 2, "quota_used": 1,
                                 "remaining": 1, "status": "AVAILABLE"},
                    })
                return self._json(200, {
                    "status": "success", "event": "CREDIT_LEDGER_UPSERT",
                    "site": {"site_name": payload.get("site_name"),
                             "quota_period": payload.get("quota_period"),
                             "quota_limit": payload.get("quota_limit"),
                             "quota_used": 0, "remaining": payload.get("quota_limit"),
                             "status": "AVAILABLE"},
                })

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


def test_callback_busy_retry_and_network_get():
    mock = _MockBrain().start()
    saved = {k: os.environ.get(k) for k in
             ("APPS_SCRIPT_URL", "APPS_SCRIPT_TOKEN", "CP_LEDGER_BACKEND_FILE")}
    try:
        os.environ.pop("CP_LEDGER_BACKEND_FILE", None)
        os.environ["APPS_SCRIPT_URL"] = "http://127.0.0.1:%d/exec" % mock.port
        os.environ["APPS_SCRIPT_TOKEN"] = "mock-apps-token-step3"  # local mock only

        started = time.monotonic()
        allowed, info = cp_ledger.consume_credit("replicate", 1)
        elapsed = time.monotonic() - started
        assert allowed is True, info
        assert info["remaining"] == 1 and info["site"]["site_name"] == "replicate", info
        assert elapsed >= 2.5, "ERR_BUSY should retry after 3s (elapsed=%.1fs)" % elapsed
        use_reqs = [r for r in mock.requests
                    if r.get("method") == "POST" and
                    r["payload"].get("event_type") == "CREDIT_LEDGER_USE"]
        assert len(use_reqs) == 2, "expected busy then success, got %d" % len(use_reqs)
        for req in use_reqs:
            assert req["payload"].get("site_name") == "replicate", req
            assert req["payload"].get("amount") == 1, req
            assert req["payload"].get("token") == "mock-apps-token-step3", req
            assert req["token_header"] == "mock-apps-token-step3", req

        # Upsert rides callback.sh too and forwards quota metadata.
        up = cp_ledger.upsert_credit("runway", "monthly", 5)
        assert up["status"] == "success" and up["site"]["site_name"] == "runway", up
        up_reqs = [r for r in mock.requests
                   if r.get("method") == "POST" and
                   r["payload"].get("event_type") == "CREDIT_LEDGER_UPSERT"]
        assert len(up_reqs) == 1, up_reqs
        assert up_reqs[0]["payload"].get("quota_period") == "monthly", up_reqs
        assert up_reqs[0]["payload"].get("quota_limit") == 5, up_reqs

        # GET credit_ledger carries action/site_name/token + header.
        ledger = cp_ledger.get_ledger("replicate")
        assert ledger["status"] == "success" and ledger["sites"][0]["site_name"] == "replicate"
        get_reqs = [r for r in mock.requests if r.get("method") == "GET"]
        assert len(get_reqs) == 1, get_reqs
        assert get_reqs[0]["query"].get("action") == ["credit_ledger"], get_reqs
        assert get_reqs[0]["query"].get("site_name") == ["replicate"], get_reqs
        assert get_reqs[0]["query"].get("token") == ["mock-apps-token-step3"], get_reqs
        assert get_reqs[0]["token_header"] == "mock-apps-token-step3", get_reqs

        # No secrets leaked in returned data.
        assert "mock-apps-token-step3" not in json.dumps(info), info
    finally:
        for key, val in saved.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        mock.stop()


def test_static_contracts():
    client = (HERE / "cp_ledger.py").read_text(encoding="utf-8")
    for token in ("callback.sh", "CREDIT_LEDGER_USE", "CREDIT_LEDGER_UPSERT",
                  "credit_ledger", "pick_available_site", "consume_credit",
                  "CP_LEDGER_BACKEND_FILE"):
        assert token in client, token
    cp = (HERE / "control_plane.py").read_text(encoding="utf-8")
    for token in ("/cp/credits", "/cp/consume_credit", "CREDIT_CONSUMED",
                  "CREDIT_EXHAUSTED"):
        assert token in cp, token
    cb = (HERE / "callback.sh").read_text(encoding="utf-8")
    for token in ("remaining", "site_name", "quota_limit"):
        assert token in cb, token


def main():
    tests = [
        ("local JSON backend pick + consume", test_local_backend_pick_and_consume),
        ("CP /cp/credits auth + /cp/consume_credit audit", test_cp_credits_auth_and_audit),
        ("callback ERR_BUSY retry + GET forwarding", test_callback_busy_retry_and_network_get),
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
