#!/usr/bin/env python3
"""Deterministic tests for _shared/model_tier.sh (Batch B1 Phase 1).

Proves:
  * strong stages (architect, agent, repair_final) choose google/gemini-3.8-flash
    when Brain QUOTA_CHECK allows, with the free model first in fallback, and
    fall back to the fast model when denied;
  * builder / repair_1 / boilerplate choose the fast model with ZERO Brain call;
  * Brain unreachable / no credentials falls back gracefully (offline_fallback);
  * the TIER_SELECTED log line is secret-free (token never printed).
No real network or secrets: a local mock HTTP server answers QUOTA_CHECK.
"""

import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHARED = ROOT / "_shared"
TIER = SHARED / "model_tier.sh"
TOKEN = "test-secret-token-not-real-456"
FAST = "opencode/deepseek-v4.1-flash-free"
FAST_FB = "opencode/deepseek-v4.1-flash-free,google/gemini-3.5-flash-lite"
STRONG = "google/gemini-3.8-flash"
STRONG_FB = "opencode/deepseek-v4.1-flash-free,google/gemini-3.5-flash-lite"
ALLOW = {
    "status": "success",
    "event": "QUOTA_CHECK",
    "allowed": True,
    "strong_calls": 1,
    "cap": 15,
}
DENY = {
    "status": "success",
    "event": "QUOTA_CHECK",
    "allowed": False,
    "reason": "STRONG_QUOTA_EXCEEDED",
    "strong_calls": 15,
    "cap": 15,
}


class MockState:
    def __init__(self, response):
        self.response = response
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
            body = json.dumps(state.response).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass

    return Handler


def run_select(stage, url=None, token=TOKEN, timeout=None):
    state = MockState(ALLOW)
    server = None
    thread = None
    if url is None:
        state.response = ALLOW
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = "http://127.0.0.1:%d/exec" % server.server_address[1]
    env = dict(os.environ)
    env.pop("VERCEL_URL", None)
    env.pop("MODEL", None)
    env.pop("FALLBACK_MODEL", None)
    if url == "":
        env.pop("APPS_SCRIPT_URL", None)
        env.pop("APPS_SCRIPT_TOKEN", None)
    else:
        env["APPS_SCRIPT_URL"] = url
        env["APPS_SCRIPT_TOKEN"] = token
    if timeout is not None:
        env["MODEL_TIER_TIMEOUT"] = str(timeout)
    script = (
        'source "%s"\n'
        'select_stage_model "$STAGE"\n'
        'printf "MODEL=%%s\\nFALLBACK=%%s\\nTIER=%%s\\nREASON=%%s\\n" '
        '"$SELECTED_MODEL" "$SELECTED_FALLBACK" "$SELECTED_TIER" "$SELECTED_REASON"\n'
    ) % TIER
    env["STAGE"] = stage
    started = time.monotonic()
    try:
        proc = subprocess.run(
            ["bash", "-c", script],
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            timeout=50,
        )
    finally:
        elapsed = time.monotonic() - started
        if server is not None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
    return proc, state, elapsed


def parse_fields(stdout):
    out = {}
    for line in stdout.splitlines():
        if "=" in line and not line.startswith("TIER_SELECTED"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def main():
    tested = 0

    # 1) Strong stages allowed -> strong model + fallback, one QUOTA_CHECK.
    for stage in ("architect", "agent", "repair_final"):
        proc, state, _ = run_select(stage)
        out = proc.stdout + proc.stderr
        assert proc.returncode == 0, (stage, proc.returncode, out)
        f = parse_fields(proc.stdout)
        assert f == {"MODEL": STRONG, "FALLBACK": STRONG_FB,
                     "TIER": "strong", "REASON": "policy"}, (stage, f, out)
        assert len(state.requests) == 1, (stage, len(state.requests))
        req = state.requests[0]
        body = json.loads(req["body"])
        assert body.get("event_type") == "QUOTA_CHECK", body
        assert body.get("stage") == stage, body
        assert req["headers"].get("x-artgen-token") == TOKEN
        assert ("TIER_SELECTED stage=%s tier=strong model=%s reason=policy"
                % (stage, STRONG)) in out, out
        assert TOKEN not in out, "token leaked"
        tested += 1

    # 2) Strong stages denied -> circuit breaker falls back to fast model.
    for stage in ("architect", "agent", "repair_final"):
        state = MockState(DENY)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = "http://127.0.0.1:%d/exec" % server.server_address[1]
        try:
            env = dict(os.environ)
            env.pop("VERCEL_URL", None)
            env.pop("MODEL", None)
            env.pop("FALLBACK_MODEL", None)
            env["APPS_SCRIPT_URL"] = url
            env["APPS_SCRIPT_TOKEN"] = TOKEN
            env["STAGE"] = stage
            script = (
                'source "%s"\n'
                'select_stage_model "$STAGE"\n'
                'printf "MODEL=%%s\\nFALLBACK=%%s\\nTIER=%%s\\nREASON=%%s\\n" '
                '"$SELECTED_MODEL" "$SELECTED_FALLBACK" "$SELECTED_TIER" "$SELECTED_REASON"\n'
            ) % TIER
            proc = subprocess.run(
                ["bash", "-c", script], cwd=str(ROOT), env=env,
                text=True, capture_output=True, timeout=50)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        out = proc.stdout + proc.stderr
        assert proc.returncode == 0, (stage, out)
        f = parse_fields(proc.stdout)
        assert f == {"MODEL": FAST, "FALLBACK": FAST_FB,
                     "TIER": "fast", "REASON": "circuit_breaker"}, (stage, f, out)
        assert len(state.requests) == 1, (stage, len(state.requests))
        assert ("TIER_SELECTED stage=%s tier=fast model=%s reason=circuit_breaker"
                % (stage, FAST)) in out, out
        assert TOKEN not in out
        tested += 1

    # 3) Fast stages never call the Brain, even when credentials are present.
    for stage in ("builder", "repair_1", "boilerplate"):
        proc, state, _ = run_select(stage)
        out = proc.stdout + proc.stderr
        assert proc.returncode == 0, (stage, out)
        f = parse_fields(proc.stdout)
        assert f == {"MODEL": FAST, "FALLBACK": FAST_FB,
                     "TIER": "fast", "REASON": "policy"}, (stage, f, out)
        assert len(state.requests) == 0, (stage, state.requests)
        assert ("TIER_SELECTED stage=%s tier=fast model=%s reason=policy"
                % (stage, FAST)) in out, out
        tested += 1

    # 4) No Brain credentials -> offline_fallback, fast model.
    proc, state, _ = run_select("architect", url="")
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    f = parse_fields(proc.stdout)
    assert f == {"MODEL": FAST, "FALLBACK": FAST_FB,
                 "TIER": "fast", "REASON": "offline_fallback"}, (f, out)
    assert ("TIER_SELECTED stage=architect tier=fast model=%s reason=offline_fallback"
            % FAST) in out, out
    assert len(state.requests) == 0
    tested += 1

    # 5) Brain unreachable -> graceful offline fallback (bounded, no crash).
    proc, state, elapsed = run_select(
        "agent", url="http://127.0.0.1:1/exec", timeout=2)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert elapsed < 12, "unreachable fallback took %.1fs" % elapsed
    f = parse_fields(proc.stdout)
    assert f == {"MODEL": FAST, "FALLBACK": FAST_FB,
                 "TIER": "fast", "REASON": "offline_fallback"}, (f, out)
    assert ("TIER_SELECTED stage=agent tier=fast model=%s reason=offline_fallback"
            % FAST) in out, out
    assert TOKEN not in out
    tested += 1

    print("RESULT pass=%d fail=0 (strong_allow=3 strong_deny=3 fast_zero_call=3 offline=2)"
          % tested)
    return 0


if __name__ == "__main__":
    sys.exit(main())
