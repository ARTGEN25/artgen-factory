#!/usr/bin/env python3
"""Deterministic tests for _shared/local_check.sh (Batch B1 Phase 2).

Proves the Builder mid-stage loop catches broken JS/TS/Python files with a
non-zero exit and concise error summary, and passes (exit 0) once fixed.
No network, no long-lived server, temp dirs only.
"""

import glob
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCAL_CHECK = ROOT / "_shared" / "local_check.sh"


def run_check(work_dir, task_type="web_3d"):
    proc = subprocess.run(
        ["bash", str(LOCAL_CHECK), str(work_dir), task_type],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        timeout=90,
    )
    return proc


def write(path, text, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mode is not None:
        os.chmod(path, mode)


def main():
    before_tmp = set(glob.glob("/tmp/artgen_local_check.*"))
    cases = 0

    # 1) Python: compileall catches a syntax error, passes once fixed.
    with tempfile.TemporaryDirectory(prefix="lc_py_") as td:
        d = Path(td)
        write(d / "requirements.txt", "")
        write(d / "app.py", "def main(:\n    pass\n")
        p = run_check(d, "bot")
        out = p.stdout + p.stderr
        assert p.returncode != 0, "broken python must fail: %r" % out
        assert "LOCAL_CHECK_FAIL check=compileall" in p.stderr, p.stderr
        assert "app.py" in p.stderr and "SyntaxError" in p.stderr, p.stderr
        assert "LOCAL_CHECK_OK" not in p.stdout, p.stdout

        write(d / "app.py", "def main():\n    return 42\n")
        p = run_check(d, "bot")
        assert p.returncode == 0, p.stdout + p.stderr
        assert "LOCAL_CHECK_OK" in p.stdout, p.stdout
        cases += 1

    # 2) Static HTML/JS: node --check catches broken JS; missing index fails.
    with tempfile.TemporaryDirectory(prefix="lc_static_") as td:
        d = Path(td)
        write(d / "index.html", "<!doctype html><title>x</title>\n")
        write(d / "app.js", "const broken = ;\n")
        p = run_check(d, "web_3d")
        assert p.returncode != 0, "broken js must fail: %r" % (p.stdout + p.stderr)
        assert "LOCAL_CHECK_FAIL check=node_check:app.js" in p.stderr, p.stderr
        assert "SyntaxError" in p.stderr, p.stderr
        assert "LOCAL_CHECK_OK" not in p.stdout

        write(d / "app.js", "const ok = 1;\nconsole.log(ok);\n")
        p = run_check(d, "web_3d")
        assert p.returncode == 0, p.stdout + p.stderr
        assert "LOCAL_CHECK_OK" in p.stdout, p.stdout

        (d / "index.html").unlink()
        p = run_check(d, "web_3d")
        assert p.returncode != 0, "missing index.html must fail"
        assert "LOCAL_CHECK_FAIL check=html_entry" in p.stderr, p.stderr
        assert "missing index.html" in p.stderr, p.stderr
        cases += 1

    # 3) JS/TS: tsc (via local tool stub) catches broken TS and npm build
    #    catches a failing build script; both pass once fixed.
    with tempfile.TemporaryDirectory(prefix="lc_ts_") as td:
        d = Path(td)
        write(d / "package.json", json.dumps({
            "name": "lc-ts-test",
            "version": "1.0.0",
            "scripts": {"build": "node -e \"throw new Error('BUILD_BROKEN_EXACT')\""},
        }))
        write(d / "tsconfig.json", "{}\n")
        write(d / "src" / "app.ts", "const n: number = ;\n")
        # Local tsc stub: deterministic TS error for the broken file, clean
        # pass once fixed (keeps the test offline and toolchain-independent).
        write(d / "node_modules" / ".bin" / "tsc",
              "#!/usr/bin/env bash\n"
              "if grep -q '= ;' src/app.ts; then\n"
              "  echo \"src/app.ts(1,22): error TS1110: Type expected.\" >&2\n"
              "  exit 1\n"
              "fi\n"
              "exit 0\n", mode=0o755)
        p = run_check(d, "fullstack")
        out = p.stdout + p.stderr
        assert p.returncode != 0, "broken TS must fail: %r" % out
        assert "LOCAL_CHECK_FAIL check=tsc" in p.stderr, p.stderr
        assert "app.ts" in p.stderr and "error TS1110" in p.stderr, p.stderr
        assert "LOCAL_CHECK_FAIL check=npm_build" in p.stderr, p.stderr
        assert "BUILD_BROKEN_EXACT" in p.stderr, p.stderr

        write(d / "src" / "app.ts", "const n: number = 1;\n")
        write(d / "package.json", json.dumps({
            "name": "lc-ts-test",
            "version": "1.0.0",
            "scripts": {"build": "node -e \"console.log('build ok')\""},
        }))
        p = run_check(d, "fullstack")
        assert p.returncode == 0, p.stdout + p.stderr
        assert "LOCAL_CHECK_OK" in p.stdout, p.stdout
        cases += 1

    after_tmp = set(glob.glob("/tmp/artgen_local_check.*"))
    assert after_tmp == before_tmp, "temp files left: %s" % (after_tmp - before_tmp)

    print("RESULT pass=%d fail=0 (python=compileall, static=node_check+html_entry, "
          "ts=tsc+npm_build, temp-clean)" % cases)
    return 0


if __name__ == "__main__":
    sys.exit(main())
