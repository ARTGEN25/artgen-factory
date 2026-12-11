#!/usr/bin/env python3
"""_shared/learn_sync.py — publish generic lessons + session rows.

Reads the deduped lessons produced by `learn.py` during the QA repair loop and
appends only the new ones to `ARTGEN25/artgen-memory`, then adds one light
session row for a verified build. Never writes project code, paths, or secrets.

    python3 _shared/learn_sync.py <project> <task_type> <task_id> <status> \
        <run_url> [archive_url] [apk_url]

Requires `ARTGEN_PAT` in the environment. Exit is always 0: memory is
best-effort and must never fail a build.
"""

import datetime
import os
import shutil
import subprocess
import sys
import tempfile

OWNER = "ARTGEN25"
REPO = "artgen-memory"
LESSONS = "/tmp/artgen_lessons.md"


def scrub(text, token):
    return (text or "").replace(token, "***")


def run(cmd, env, check=False):
    return subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)


def main(argv):
    if len(argv) < 5:
        print("LEARN_SYNC: usage: project task_type task_id status run_url [archive] [apk]")
        return 0
    project, ttype, task_id, status, run_url = argv[:5]
    archive_url = argv[5] if len(argv) > 5 else ""
    apk_url = argv[6] if len(argv) > 6 else ""

    token = os.environ.get("ARTGEN_PAT", "").strip()
    if not token:
        print("LEARN_SYNC: skip (ARTGEN_PAT missing)")
        return 0

    lessons = []
    if os.path.isfile(LESSONS):
        with open(LESSONS, encoding="utf-8") as fh:
            lessons = [ln.rstrip() for ln in fh if ln.strip()]

    if not lessons and status != "VERIFIED":
        print("LEARN_SYNC: nothing to sync")
        return 0

    url = "https://x-access-token:%s@github.com/%s/%s.git" % (token, OWNER, REPO)
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/true")
    work = tempfile.mkdtemp(prefix="/tmp/memory_sync.")
    repo = os.path.join(work, "repo")
    changed = []

    try:
        res = run(["git", "clone", "--quiet", "--depth", "1", url, repo], env)
        if res.returncode != 0:
            print("LEARN_SYNC: clone failed (%s)" % scrub(res.stderr, token)[:160])
            return 0

        if lessons:
            target = os.path.join(repo, "learnings", "mistakes_fixed.md")
            with open(target, encoding="utf-8") as fh:
                text = fh.read()
            seen = set(ln.strip() for ln in text.splitlines() if ln.strip())
            fresh = [ln for ln in lessons if ln.strip() not in seen]
            if fresh:
                with open(target, "a", encoding="utf-8") as fh:
                    fh.write("\n" + "\n".join(fresh) + "\n")
                changed.append("learnings +%d" % len(fresh))
                print("LEARN_SYNC: added %d generic lesson(s)" % len(fresh))

        if status == "VERIFIED" and run_url:
            sess = os.path.join(repo, "sessions", "README.md")
            with open(sess, encoding="utf-8") as fh:
                stext = fh.read()
            if run_url not in stext:
                day = datetime.date.today().isoformat()
                link = apk_url or archive_url or run_url
                row = "| %s | `%s` / `%s` | %s | `%s` | %s |" % (
                    day, project, task_id, ttype, status, link)
                marker = "|---|---|---|---|---|\n"
                if marker in stext:
                    stext = stext.replace(marker, marker + row + "\n", 1)
                    with open(sess, "w", encoding="utf-8") as fh:
                        fh.write(stext)
                    changed.append("session")
                    print("LEARN_SYNC: session row added")

        if not changed:
            print("LEARN_SYNC: already up to date")
            return 0

        for cmd in (
            ["git", "-C", repo, "config", "user.name", "Verma"],
            ["git", "-C", repo, "config", "user.email", "vermathesv9229@gmail.com"],
            ["git", "-C", repo, "add", "-A"],
            ["git", "-C", repo, "commit", "-q", "-m",
             "learn(%s): %s" % (project, ", ".join(changed))],
        ):
            res = run(cmd, env)
            if res.returncode != 0:
                print("LEARN_SYNC: git step failed (%s)" % scrub(res.stderr, token)[:160])
                return 0

        for attempt in (1, 2, 3):
            res = run(["git", "-C", repo, "push", "--quiet", "origin", "HEAD:main"], env)
            if res.returncode == 0:
                print("LEARN_SYNC: pushed (%s)" % ", ".join(changed))
                return 0
            print("LEARN_SYNC: push retry %d (%s)" % (attempt, scrub(res.stderr, token)[:140]))
            run(["git", "-C", repo, "pull", "--rebase", "--quiet", "origin", "main"], env)
        print("LEARN_SYNC: push gave up (commit kept locally in CI only)")
    except Exception as exc:
        print("LEARN_SYNC: skipped (%s)" % scrub(str(exc), token)[:180])
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
