#!/usr/bin/env python3
"""Deterministic tests for the web_to_apk source_project contract in
_shared/android_build.sh (no network, no secrets, no Android SDK).

Covers:
  * explicit SOURCE_PROJECT wins over prompt text;
  * structured SOURCE_PROJECT: / EXISTING WEB PROJECT: lines are parsed;
  * prose is never mined for a slug; <name>-apk fallback still works;
  * invalid slugs and NAME == SOURCE are rejected;
  * a failed web_builds download records ERR_DRIVE (not ERR_BUILD).
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "_shared" / "android_build.sh"


def run_helper(expr, env_overrides):
    env = dict(os.environ)
    env.update({
        "ANDROID_BUILD_LIB_ONLY": "1",
        "TASK_TYPE": "web_to_apk",
        "PROJECT_NAME": "solar-3d-lab-apk",
        "SOURCE_PROJECT": "",
        "PROMPT": "",
    })
    env.update(env_overrides)
    code = "source %s\n%s" % (str(SCRIPT), expr)
    return subprocess.run(
        ["bash", "-c", code], env=env, text=True,
        capture_output=True, timeout=30)


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def main():
    cases = 0

    # 1) Explicit SOURCE_PROJECT wins; case normalized.
    p = run_helper("source_project", {
        "SOURCE_PROJECT": "My-Web",
        "PROMPT": "SOURCE_PROJECT: other-web\nBuild it",
    })
    check(p.returncode == 0 and p.stdout.strip() == "my-web",
          "explicit source: rc=%s out=%r err=%r" % (p.returncode, p.stdout, p.stderr))
    cases += 1

    # 2) Structured lines from description, including prose before the line.
    for prompt in (
        "Build the APK from the existing web app\nSOURCE_PROJECT: solar-3d-lab",
        "GOAL: package it\nEXISTING WEB PROJECT: solar-3d-lab\nTARGET_PROJECT: solar-3d-lab-apk",
        "existing web project : SOLAR-3D-LAB",
    ):
        p = run_helper("source_project", {
            "PROJECT_NAME": "another-apk", "PROMPT": prompt})
        check(p.returncode == 0 and p.stdout.strip() == "solar-3d-lab",
              "structured source for %r -> %r" % (prompt, p.stdout))
    cases += 1

    # 3) Prose is never mined; fallback strips -apk from PROJECT_NAME.
    p = run_helper("source_project", {
        "PROJECT_NAME": "solar-3d-lab-apk",
        "PROMPT": "Please package the solar-3d-lab web project into an APK",
    })
    check(p.stdout.strip() == "solar-3d-lab",
          "fallback should strip -apk, got %r" % p.stdout)
    p = run_helper("source_project", {
        "PROJECT_NAME": "new-app", "PROMPT": "Build from solar-3d-lab",
    })
    check(p.stdout.strip() == "", "prose must not become a source: %r" % p.stdout)
    cases += 1

    # 4) resolve_web_source rejects invalid slugs and NAME == SOURCE.
    p = run_helper("resolve_web_source", {
        "PROJECT_NAME": "solar-3d-lab-apk", "SOURCE_PROJECT": "Bad_Slug"})
    check(p.returncode != 0 and "valid source project slug" in p.stdout,
          "bad slug: rc=%s out=%r" % (p.returncode, p.stdout))
    p = run_helper("resolve_web_source", {
        "PROJECT_NAME": "solar-3d-lab", "SOURCE_PROJECT": "solar-3d-lab"})
    check(p.returncode != 0 and "must differ from SOURCE" in p.stdout,
          "collision: rc=%s out=%r" % (p.returncode, p.stdout))
    p = run_helper("resolve_web_source", {
        "PROJECT_NAME": "solar-3d-lab-apk",
        "PROMPT": "SOURCE_PROJECT: solar-3d-lab\nBuild"})
    check(p.returncode == 0 and p.stdout.strip() == "solar-3d-lab",
          "valid resolve: rc=%s out=%r" % (p.returncode, p.stdout))
    cases += 1

    # 5) Download failure sets FAIL_CODE=ERR_DRIVE before fail().
    with tempfile.TemporaryDirectory(prefix="android_src_") as td:
        t = Path(td)
        shared = t / "_shared"
        shared.mkdir()
        fake_cb = shared / "callback.sh"
        fake_cb.write_text("#!/usr/bin/env bash\necho 'DRIVE_DOWNLOAD_FAILED' >&2\nexit 7\n")
        os.chmod(fake_cb, 0o755)
        env = dict(os.environ)
        env.update({
            "ANDROID_BUILD_LIB_ONLY": "1",
            "PROJECT_NAME": "solar-3d-lab-apk",
            "TASK_TYPE": "web_to_apk",
        })
        code = (
            "source %s\n"
            "REPO_ROOT=%s\n"
            "BUILD_LOG=%s\n"
            "fail() { echo \"FAIL_CODE=$FAIL_CODE\"; exit 1; }\n"
            "fetch_web_archive solar-3d-lab /tmp/should-not-exist.tar.gz\n"
        ) % (str(SCRIPT), str(t), str(t / "build.log"))
        p = subprocess.run(["bash", "-c", code], env=env, text=True,
                           capture_output=True, timeout=30)
        out = p.stdout + p.stderr
        check(p.returncode == 1, "download failure rc: %s" % p.returncode)
        check("FAIL_CODE=ERR_DRIVE" in out,
              "expected ERR_DRIVE, got: %r" % out)
        check("ERR_BUILD" not in out, "must not fall back to ERR_BUILD: %r" % out)
    cases += 1

    print("RESULT pass=%d fail=0 (source contract + ERR_DRIVE)" % cases)
    return 0


if __name__ == "__main__":
    sys.exit(main())
