#!/usr/bin/env python3
"""Deterministic local mock HTTP test for _shared/callback.sh retries.

Covers the agent.yml callback path: callback.sh post with an AGENT-shaped
payload must retry transient 200 ERR_BUSY responses (both direct Brain and
Gateway-forwarded envelopes) up to 4 attempts with 3s->7s->15s backoff, and
must fail fast (no retry) on 401 Unauthorized. No real network or secrets.
"""

import glob
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CALLBACK = ROOT / "_shared" / "callback.sh"
AGENT = ROOT / ".github" / "workflows" / "agent.yml"
TOKEN = "test-secret-token-not-real-123"
BUSY_DIRECT = {
    "status": "error",
    "retryable": True,
    "code": "ERR_BUSY",
    "message": "busy direct",
}
BUSY_GATEWAY = {
    "status": "forwarded",
    "ok": False,
    "retryable": True,
    "error": "ERR_BUSY",
    "apps_script": {
        "status": "error",
        "retryable": True,
        "code": "ERR_BUSY",
        "message": "busy gateway",
    },
}
OK = {"status": "success", "ok": True, "event_type": "TASK_RESULT"}


class MockState:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.lock = threading.Lock()


def make_handler(state):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            with state.lock:
                state.requests.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": raw.decode("utf-8", "replace"),
                })
                if len(state.responses) > 1:
                    status, payload = state.responses.pop(0)
                else:
                    status, payload = state.responses[0]
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass

    return Handler


def run_post(responses, payload):
    state = MockState(responses)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:%d/exec" % server.server_address[1]
    env = dict(os.environ)
    env.update({
        "APPS_SCRIPT_URL": url,
        "APPS_SCRIPT_TOKEN": TOKEN,
        "APPS_SCRIPT": "",
    })
    env.pop("VERCEL_URL", None)
    started = time.monotonic()
    try:
        proc = subprocess.run(
            ["bash", str(CALLBACK), "post", json.dumps(payload)],
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            timeout=40,
        )
    finally:
        elapsed = time.monotonic() - started
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    return proc, state, elapsed, url


def main():
    before_tmp = set(glob.glob("/tmp/artgen_cb.*"))

    agent_src = AGENT.read_text(encoding="utf-8")
    assert 'bash _shared/callback.sh post "$RESULT_JSON"' in agent_src, \
        "agent.yml must post through _shared/callback.sh"
    assert '"run_id": run_id' in agent_src and "RUN_ID: ${{ github.run_id }}" in agent_src, \
        "agent.yml callback payload must include run_id"
    assert "urllib.request" not in agent_src, \
        "agent.yml must not inline its own urllib callback"

    payload = {
        "source": "agent-check",
        "task_id": "agent-check",
        "run_id": "999",
        "mode": "AGENT",
        "status": "success",
        "message": "mode=AGENT task=agent-check status=success",
        "run_url": "https://example.invalid/actions/runs/999",
        "full_log": "",
    }

    # 1) 2x ERR_BUSY (direct Brain + Gateway envelope) -> success on attempt 3.
    proc, state, elapsed, _ = run_post(
        [(200, BUSY_DIRECT), (200, BUSY_GATEWAY), (200, OK)], payload
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, "retry scenario failed rc=%s out=%r" % (proc.returncode, out)
    assert "CALLBACK_POST_OK" in proc.stdout, out
    assert len(state.requests) == 3, "expected 3 attempts, got %d" % len(state.requests)
    assert "CALLBACK_RETRY attempt=1/4 in 3s" in proc.stderr, out
    assert "CALLBACK_RETRY attempt=2/4 in 7s" in proc.stderr, out
    assert elapsed >= 9.5, "expected 3s+7s backoff, elapsed=%.1fs" % elapsed
    assert TOKEN not in out, "token leaked to output"
    for req in state.requests:
        assert req["path"] == "/exec"
        assert req["headers"].get("x-artgen-token") == TOKEN
        body = json.loads(req["body"])
        assert body.get("token") == TOKEN
        assert body.get("run_id") == "999"
        assert body.get("mode") == "AGENT"

    # 2) 401 Unauthorized -> fail fast, exactly one attempt, no body/secret leak.
    proc, state, elapsed, _ = run_post(
        [(401, {"status": "error", "message": "Unauthorized %s https://secret.invalid/x" % TOKEN})],
        payload,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0, "401 must fail"
    assert len(state.requests) == 1, "401 must not be retried (got %d)" % len(state.requests)
    assert elapsed < 2.5, "401 must fail fast (elapsed=%.1fs)" % elapsed
    assert "CALLBACK_RETRY" not in out, out
    assert TOKEN not in out and "secret.invalid" not in out, "secret/url leaked: %r" % out

    # 3) Non-retryable HTTP 200 error -> fail fast, exactly one attempt.
    proc, state, elapsed, _ = run_post(
        [(200, {
            "status": "forwarded",
            "ok": False,
            "retryable": False,
            "error": "bad request",
            "apps_script": {"status": "error", "message": "bad request"},
        })],
        payload,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0, "non-retryable error must fail"
    assert len(state.requests) == 1, "non-retryable error must not retry"
    assert "CALLBACK_RETRY" not in out, out

    after_tmp = set(glob.glob("/tmp/artgen_cb.*"))
    assert after_tmp == before_tmp, "temp files left behind: %s" % (after_tmp - before_tmp)

    print("RESULT pass=3 fail=0 (attempts=3, backoff=3s+7s, fail-fast=401/nonretryable, temp-clean)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
