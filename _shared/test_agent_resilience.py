#!/usr/bin/env python3
"""Deterministic checks for AGENT stall/stdio/rate-limit safety + live watch wiring.

Covers:
  * agent.yml passes bounded --timeout + --stall-timeout and non-interactive
    retry_agent.sh closes stdin (/dev/null) for opencode;
  * a provider quota/high-demand loop is aborted early and falls back to the
    next model instead of burning the whole wall-clock budget;
  * silent stalls kill the process group and report ERR_TIMEOUT;
  * agent.yml + product-build.yml export WATCH_TOKEN to the detached watcher,
    prove LIVE_WATCH_READY before the step exits, keep a PID, start tunnel
    attach detached with TASK_PROGRESS, and kill everything in cleanup.
No real network, models, or secrets: a local fake opencode is used.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHARED = ROOT / "_shared"
RETRY = SHARED / "retry_agent.sh"
MODEL_TIER = SHARED / "model_tier.sh"
AGENT = ROOT / ".github" / "workflows" / "agent.yml"
PRODUCT = ROOT / ".github" / "workflows" / "product-build.yml"

FAKE_OPENCODE = r'''#!/usr/bin/env bash
set -uo pipefail
model=""
prev=""
for arg in "$@"; do
  if [ "$prev" = "--model" ]; then model="$arg"; fi
  prev="$arg"
done
if [ -z "$model" ]; then
  echo "MISSING_MODEL"
  exit 40
fi
# Any readable stdin means retry_agent.sh failed to close it.
if IFS= read -r line; then
  echo "UNEXPECTED_STDIN:$line"
  exit 41
fi
case "$model" in
  test/happy)
    echo "AGENT_OK model=$model"
    exit 0
    ;;
  test/stall)
    echo "AGENT_THINKING model=$model"
    sleep 60
    ;;
  test/rate-limit)
    echo "retrying (attempt 2): Rate limit exceeded for model quota-model (limit: 20 requests per day on Free Tier)."
    sleep 60
    ;;
  test/fallback)
    echo "AGENT_FALLBACK_OK model=$model"
    exit 0
    ;;
  *)
    echo "UNEXPECTED_MODEL:$model"
    exit 42
    ;;
esac
'''


def test_static_contracts():
    agent = AGENT.read_text(encoding="utf-8")
    product = PRODUCT.read_text(encoding="utf-8")
    retry = RETRY.read_text(encoding="utf-8")
    tier = MODEL_TIER.read_text(encoding="utf-8")

    assert "AGENT_TIMEOUT: '600'" in agent, "agent timeout must be bounded to 600s"
    assert "AGENT_STALL_TIMEOUT: '240'" in agent, "agent must pass a stall timeout"
    assert "AGENT_TIMEOUT: '1200'" not in agent, "1200s attempt budget regressed"
    assert ('''--timeout "$AGENT_TIMEOUT" --stall-timeout "$AGENT_STALL_TIMEOUT"'''
            in agent), "agent.yml must pass both timeout and stall timeout"
    assert "--max-attempts 2" in agent
    assert ") >\"$OUT_FILE\" 2>&1 </dev/null &" in retry, \
        "retry_agent.sh must close stdin for opencode"
    assert "rate limit exceeded for model" in retry, \
        "retry_agent.sh must detect provider quota-exhaustion loops"
    assert '--stall-timeout) STALL=' in retry
    assert ("STRONG_FALLBACK=\"${STRONG_FALLBACK:-opencode/deepseek-v4.1-flash-free,"
            "google/gemini-3.5-flash-lite}\"") in tier, \
        "strong fallback must prefer the free model over another Google quota slot"

    for name, src in (("agent.yml", agent), ("product-build.yml", product)):
        assert "export WATCH_TOKEN" in src, "%s must export the watch token" % name
        assert src.index("export WATCH_TOKEN") < src.index("nohup python3 _shared/live_watch.py"), \
            "%s must export token before starting live_watch.py" % name
        i = src.index("nohup python3 _shared/live_watch.py")
        watcher = src[i:i + 300]
        assert "</dev/null >/tmp/live_watch.log 2>&1 &" in watcher, \
            "%s watcher must be detached with stdin closed and a real log" % name
        assert 'echo "$WATCH_PID" > /tmp/live_watch.pid' in src
        assert "grep -q '^LIVE_WATCH_READY' /tmp/live_watch.log" in src, \
            "%s must prove the watcher bound before the step exits" % name
        assert "nohup bash /tmp/watch_attach.sh </dev/null >/tmp/watch_attach.log 2>&1 &" in src
        assert "echo $! > /tmp/watch_attach.pid" in src
        assert '"attach_url":"%s"' in src and '"attach_pin":"%s"' in src
        assert "bash _shared/callback.sh post \"$BODY\"" in src
        assert "bash _shared/tunnel_mgr.sh stop watch16" in src
        assert "/tmp/watch_attach.pid" in src and "/tmp/live_watch.pid" in src
        cleanup = src[src.index("- name: Stop live watcher (cleanup)"):]
        assert 'kill "$PID"' in cleanup and 'kill "$APID"' in cleanup


def run_retry(tmp, fake, args, stdin_text="SHOULD_NOT_REACH_OPENCODE\n"):
    work = os.path.join(tmp, "work")
    os.makedirs(work, exist_ok=True)
    prompt = os.path.join(tmp, "prompt.txt")
    with open(prompt, "w", encoding="utf-8") as fh:
        fh.write("make a small change\n")
    log = os.path.join(tmp, "agent.log")
    side = os.path.join(tmp, "diag.stage")
    env = dict(os.environ)
    env.pop("MODEL", None)
    env.pop("FALLBACK_MODEL", None)
    env["OPENCODE_BIN"] = fake
    env["RETRY_AGENT_POLL_SEC"] = "1"
    cmd = [
        "bash", str(RETRY), "--stage", "agent", "--prompt", prompt,
        "--dir", work, "--log", log, "--side", side,
    ] + list(args)
    started = time.monotonic()
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env, input=stdin_text,
                          text=True, capture_output=True, timeout=30)
    elapsed = time.monotonic() - started
    diag = {}
    if os.path.isfile(side):
        for line in open(side, encoding="utf-8").read().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                diag[k] = v.strip()
    log_text = open(log, encoding="utf-8", errors="replace").read() if os.path.isfile(log) else ""
    return proc, diag, log_text, elapsed


def test_retry_agent_runtime():
    tmp = tempfile.mkdtemp(prefix="agent_res_")
    try:
        fake = os.path.join(tmp, "opencode")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(FAKE_OPENCODE)
        os.chmod(fake, 0o755)

        # 1) Non-interactive stdin + clean success on the first attempt.
        proc, diag, log_text, _ = run_retry(
            tmp, fake,
            ["--model", "test/happy", "--timeout", "20",
             "--stall-timeout", "5", "--max-attempts", "1"])
        assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr, log_text)
        assert "UNEXPECTED_STDIN" not in log_text and "UNEXPECTED_STDIN" not in proc.stderr
        assert diag.get("DIAG_CODE") == "OK", diag
        assert diag.get("DIAG_ATTEMPTS") == "1", diag
        assert diag.get("DIAG_MODEL") == "test/happy", diag
        assert "AGENT_OK model=test/happy" in log_text, log_text

        # 2) Silent hang with no file changes dies on the stall guard, not the
        #    hard timeout (30s) and long before the 60s fake sleep.
        proc, diag, log_text, elapsed = run_retry(
            tmp, fake,
            ["--model", "test/stall", "--timeout", "30",
             "--stall-timeout", "2", "--max-attempts", "1"])
        assert proc.returncode != 0, (proc.returncode, log_text)
        assert diag.get("DIAG_CODE") == "ERR_TIMEOUT", (diag, log_text)
        assert "killed by stall:" in log_text, log_text
        assert elapsed < 15, "stall kill took %.1fs" % elapsed

        # 3) Provider quota-exhaustion loop is aborted early and the fallback
        #    model completes the turn instead of burning 600/1200s.
        proc, diag, log_text, elapsed = run_retry(
            tmp, fake,
            ["--model", "test/rate-limit", "--fallback", "test/fallback",
             "--timeout", "30", "--stall-timeout", "20", "--max-attempts", "2"])
        assert proc.returncode == 0, (proc.returncode, diag, log_text)
        assert diag.get("DIAG_CODE") == "OK", diag
        assert diag.get("DIAG_ATTEMPTS") == "2", diag
        assert diag.get("DIAG_MODEL") == "test/fallback", diag
        assert "killed by rate_limit:quota_exhausted" in log_text, log_text
        assert "retry in 5s with next model" in log_text, log_text
        assert "AGENT_FALLBACK_OK model=test/fallback" in log_text, log_text
        assert elapsed < 15, "rate-limit fallback took %.1fs" % elapsed
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [("static contracts (agent/stall/watcher)", test_static_contracts),
             ("retry_agent runtime (stdin/stall/rate-limit)", test_retry_agent_runtime)]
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
