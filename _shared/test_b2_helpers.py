#!/usr/bin/env python3
"""Deterministic tests for Batch B2 factory helpers (no network, no secrets).

Covers:
  * live_watch.py  : auth, GET-only endpoints, tail redaction, read-only methods
  * structure_map.py: tree pruning, exports/routes/scripts/contract, <=6000 chars
  * learn_select.py: task-type relevance, recency tie-break, byte cap
  * learn.py       : every new lesson tagged [type:...] [code:...]
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable


def _run(script, *args, **kwargs):
    return subprocess.run([PY, os.path.join(HERE, script)] + list(args),
                          capture_output=True, text=True, **kwargs)


def test_live_watch():
    tmp = tempfile.mkdtemp(prefix="lw_test_")
    log_path = os.path.join(tmp, "build.log")
    with open(log_path, "w", encoding="utf-8") as fh:
        for i in range(1, 31):
            fh.write("line %d ordinary\n" % i)
        fh.write("GET /x?token=SUPERSECRET123&a=1\n")
        fh.write("ghp_ABCDEF1234567890SECRET\n")
        fh.write("key AIzaSyA1234567890abcdef\n")
        fh.write("Authorization: Bearer abc.def-123456\n")
        fh.write("clone https://x-access-token:ghp_ZZZZZZZZZZZZ@github.com/a/b\n")

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    token = "watch-token-test-123456"
    env = dict(os.environ, WATCH_TOKEN=token)
    proc = subprocess.Popen(
        [PY, os.path.join(HERE, "live_watch.py"), "--log", log_path,
         "--port", str(port)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    base = "http://127.0.0.1:%d" % port

    def req(path, method="GET", hdr=None):
        r = urllib.request.Request(base + path, method=method)
        for k, v in (hdr or {}).items():
            r.add_header(k, v)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    try:
        line = proc.stdout.readline()
        assert line.startswith("LIVE_WATCH_READY"), line
        ok_hdr = {"x-artgen-watch-token": token}

        status, body = req("/health")
        assert status == 401 and body["error"] == "unauthorized", (status, body)

        status, body = req("/health", hdr=ok_hdr)
        assert status == 200 and body["status"] == "ok", (status, body)

        status, body = req("/status", hdr=ok_hdr)
        assert status == 200 and body["exists"] is True, (status, body)
        assert body["size"] > 0 and body["log"] == "build.log", body
        assert "lines" not in body

        status, body = req("/tail?lines=10", hdr=ok_hdr)
        assert status == 200 and body["status"] == "ok", (status, body)
        assert body["count"] <= 10 and len(body["lines"]) == body["count"]
        joined = "\n".join(body["lines"])
        for secret in ("SUPERSECRET123", "ghp_ABCDEF1234567890SECRET",
                       "AIzaSyA1234567890abcdef", "abc.def-123456",
                       "ghp_ZZZZZZZZZZZZ"):
            assert secret not in joined, "leaked %s in %r" % (secret, joined)
        assert "token=***" in joined, joined

        # Only the documented GET paths exist; there is no write path.
        status, body = req("/command?cmd=id", hdr=ok_hdr)
        assert status == 404, (status, body)
        status, body = req("/tail", method="POST", hdr=ok_hdr)
        assert status == 405, (status, body)
        status, body = req("/tail", method="DELETE", hdr=ok_hdr)
        assert status == 405, (status, body)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=4)
        shutil.rmtree(tmp, ignore_errors=True)


def test_live_watch_background():
    """A detached live_watch survives the starting shell (and token is env-only)."""
    tmp = tempfile.mkdtemp(prefix="lw_bg_")
    log_path = os.path.join(tmp, "run.log")
    ready_log = os.path.join(tmp, "live_watch.log")
    pid_path = os.path.join(tmp, "live_watch.pid")
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write("hello live watch\n")

    # Missing WATCH_TOKEN must fail fast, never bind an unauthenticated server.
    sock0 = socket.socket()
    sock0.bind(("127.0.0.1", 0))
    dead_port = sock0.getsockname()[1]
    sock0.close()
    env_no_token = {k: v for k, v in os.environ.items() if k != "WATCH_TOKEN"}
    missing = subprocess.run(
        [PY, os.path.join(HERE, "live_watch.py"), "--log", log_path,
         "--port", str(dead_port)],
        capture_output=True, text=True, timeout=5, env=env_no_token)
    assert missing.returncode == 2, (missing.returncode, missing.stderr)
    assert "WATCH_TOKEN" in missing.stderr, missing.stderr

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    token = "bg-watch-token-123456"
    cmd = (
        "export WATCH_TOKEN=%s; nohup %s %s --log %s --port %d "
        "</dev/null >%s 2>&1 & echo $! > %s"
    ) % (
        json.dumps(token), json.dumps(PY),
        json.dumps(os.path.join(HERE, "live_watch.py")),
        json.dumps(log_path), port, json.dumps(ready_log), json.dumps(pid_path),
    )
    try:
        starter = subprocess.run(["bash", "-c", cmd], capture_output=True,
                                 text=True, timeout=10)
        assert starter.returncode == 0, starter.stderr
        assert os.path.isfile(pid_path), "pid file missing"
        with open(pid_path, encoding="utf-8") as fh:
            pid = int(fh.read().strip())
        base = "http://127.0.0.1:%d" % port
        ok = False
        for _ in range(40):
            try:
                req = urllib.request.Request(base + "/health", headers={
                    "x-artgen-watch-token": token})
                with urllib.request.urlopen(req, timeout=1) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                if resp.status == 200 and body.get("status") == "ok":
                    ok = True
                    break
            except Exception:
                time.sleep(0.1)
        assert ok, "background live_watch did not answer after parent shell exited"
        assert os.path.isfile(ready_log), "live_watch.log missing"
        with open(ready_log, encoding="utf-8") as fh:
            assert fh.readline().startswith("LIVE_WATCH_READY")
        os.kill(pid, 0)
    finally:
        try:
            if os.path.isfile(pid_path):
                with open(pid_path, encoding="utf-8") as fh:
                    pid = int(fh.read().strip())
                subprocess.run(["kill", str(pid)], capture_output=True)
                for _ in range(20):
                    try:
                        os.kill(pid, 0)
                    except OSError:
                        break
                    time.sleep(0.05)
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


def test_structure_map():
    tmp = tempfile.mkdtemp(prefix="map_test_")
    try:
        os.makedirs(os.path.join(tmp, "src"), exist_ok=True)
        os.makedirs(os.path.join(tmp, "node_modules", "pkg"), exist_ok=True)
        os.makedirs(os.path.join(tmp, "dist"), exist_ok=True)
        os.makedirs(os.path.join(tmp, ".git"), exist_ok=True)
        with open(os.path.join(tmp, "src", "app.ts"), "w", encoding="utf-8") as fh:
            fh.write("export function startApp() {}\n"
                     "export class Game {}\n"
                     "const app = express();\n"
                     "app.get('/api/score', handler);\n")
        with open(os.path.join(tmp, "server.py"), "w", encoding="utf-8") as fh:
            fh.write("class Api:\n    pass\n\nasync def handler():\n    pass\n\n"
                     "@app.post('/api/run')\ndef run():\n    pass\n")
        with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as fh:
            json.dump({"scripts": {"dev": "vite", "build": "vite build"}}, fh)
        with open(os.path.join(tmp, "artgen.run.json"), "w", encoding="utf-8") as fh:
            json.dump({"start": "npm run dev", "port": 3000}, fh)
        for d in ("node_modules/pkg", "dist", ".git"):
            with open(os.path.join(tmp, d, "secret-file.js"), "w", encoding="utf-8") as fh:
                fh.write("export const leaked = 1\n")

        t0 = time.time()
        res = _run("structure_map.py", tmp)
        elapsed = time.time() - t0
        assert res.returncode == 0, res.stderr
        out_path = os.path.join(tmp, "STRUCTURE_MAP.md")
        assert os.path.isfile(out_path)
        text = open(out_path, encoding="utf-8").read()
        assert len(text) <= 6000, len(text)
        assert elapsed < 1.5, elapsed
        assert "src/app.ts" in text and "/api/score" in text and "startApp" in text
        assert "server.py" in text and "/api/run" in text and "handler" in text
        assert "`dev`: `vite`" in text and "npm run dev" in text
        off = ("node_modules", "dist/", ".git")
        for needle in ("node_modules/pkg", "dist/secret", ".git/secret", "leaked"):
            assert needle not in text, needle
        # The map must never include itself in the tree.
        assert "- STRUCTURE_MAP.md" not in text

        # Larger tree still respects the 6000-char ceiling.
        for i in range(80):
            p = os.path.join(tmp, "src", "mod%02d.js" % i)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("export function fn%02d() {}\n%s\n" % (i, "// x" * 40))
        res = _run("structure_map.py", tmp)
        assert res.returncode == 0
        text2 = open(out_path, encoding="utf-8").read()
        assert len(text2) <= 6000, len(text2)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_learn_select_and_tags():
    tmp = tempfile.mkdtemp(prefix="learn_test_")
    try:
        mistakes = os.path.join(tmp, "mistakes_fixed.md")
        lines = [
            "old untagged lesson about tunnels",
            "[type:bot] [code:ERR_QA] bot-only lesson first",
            "[type:web_3d] [code:ERR_QA] web lesson one",
            "[type:fullstack] [code:ERR_BUILD] fullstack lesson",
            "[type:web_3d] [code:ERR_QA] web lesson newer",
            "[type:generic] [code:NONE] generic lesson",
        ]
        with open(mistakes, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

        res = _run("learn_select.py", mistakes, "web_3d")
        assert res.returncode == 0, res.stderr
        selected = [ln for ln in res.stdout.splitlines() if ln.strip()]
        assert any("web lesson newer" in ln for ln in selected), selected
        assert any("web lesson one" in ln for ln in selected), selected
        assert any("generic lesson" in ln for ln in selected), selected
        # Newer web lesson outranks older web lesson.
        assert selected.index("[type:web_3d] [code:ERR_QA] web lesson newer") < \
            selected.index("[type:web_3d] [code:ERR_QA] web lesson one")
        # Under a tight byte cap, relevance beats recency: bot-only is cut
        # before the on-topic web/generic lessons.
        res = _run("learn_select.py", mistakes, "web_3d", "--max-bytes", "190")
        assert res.returncode == 0
        tight = res.stdout
        assert len(tight.encode("utf-8")) <= 190
        assert "web lesson newer" in tight, tight
        assert "bot-only lesson first" not in tight, tight

        # Byte cap is enforced.
        res = _run("learn_select.py", mistakes, "web_3d", "--max-bytes", "120")
        assert res.returncode == 0
        assert len(res.stdout.encode("utf-8")) <= 120, len(res.stdout.encode("utf-8"))

        # Missing file is a silent no-op.
        res = _run("learn_select.py", os.path.join(tmp, "missing.md"), "web_3d")
        assert res.returncode == 0 and res.stdout == ""

        # learn.py tags every new lesson with type + code.
        qa = os.path.join(tmp, "qa.json")
        with open(qa, "w", encoding="utf-8") as fh:
            json.dump({"errors": ["WebGL context creation failed"]}, fh)
        out = os.path.join(tmp, "lessons.md")
        res = _run("learn.py", "--qa-report", qa, "--task-type", "web_3d",
                   "--code", "ERR_QA", "--out", out)
        assert res.returncode == 0, res.stderr
        content = open(out, encoding="utf-8").read()
        assert "[type:web_3d] [code:ERR_QA]" in content, content
        # Dedupe: running again adds nothing.
        res = _run("learn.py", "--qa-report", qa, "--task-type", "web_3d",
                   "--code", "ERR_QA", "--out", out)
        assert open(out, encoding="utf-8").read() == content
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [("live_watch", test_live_watch),
             ("live_watch background survives shell", test_live_watch_background),
             ("structure_map", test_structure_map),
             ("learn_select + learn tags", test_learn_select_and_tags)]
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
