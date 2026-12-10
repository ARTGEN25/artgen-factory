#!/usr/bin/env python3
"""_shared/context_md.py — project memory for incremental builds.

Writes CONTEXT.md into a project work dir: what the stack is, which files
matter, how it starts, what the last QA gate proved, and a changelog that is
appended across builds (so a later Architect can upgrade instead of rewrite).

    python3 _shared/context_md.py <work_dir> <project> <task_type> <brief> [incremental]

Pure standard library; never fails the build (the caller treats a non-zero exit
as a warning and still packs the archive).
"""

import datetime
import json
import os
import re
import sys

SKIP_DIRS = {
    "node_modules", ".git", "dist", "build", "out", ".gradle", ".venv",
    "__pycache__", ".next", ".cxx", ".idea", "captures", ".externalNativeBuild",
}
SKIP_FILES = {".server.pid", "qa_desktop.png", "qa_mobile.png", "qa_desktop_drawer.png"}


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def walk_files(root, limit=400):
    found = []
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith(".prompt"))
        for name in sorted(names):
            if name in SKIP_FILES or name.startswith(".prompt_") or name.endswith(".log"):
                continue
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, root)
            try:
                size = os.path.getsize(p)
            except OSError:
                continue
            lines = 0
            if name.endswith((".js", ".mjs", ".ts", ".tsx", ".jsx", ".kt", ".java", ".py",
                              ".html", ".css", ".xml", ".json", ".md", ".gradle", ".kts")):
                try:
                    with open(p, encoding="utf-8", errors="ignore") as fh:
                        lines = sum(1 for _ in fh)
                except OSError:
                    lines = 0
            found.append((rel, size, lines))
            if len(found) >= limit:
                return found
    return found


def detect_stack(root):
    notes = []
    pkg = read_json(os.path.join(root, "package.json"))
    if pkg:
        deps = pkg.get("dependencies") or {}
        dev = pkg.get("devDependencies") or {}
        scripts = pkg.get("scripts") or {}
        notes.append("Node/npm — package %s" % (pkg.get("name") or "(unnamed)"))
        if deps:
            notes.append("  runtime deps: " + ", ".join(sorted(deps))[:300])
        if dev:
            notes.append("  dev deps: " + ", ".join(sorted(dev))[:300])
        if scripts:
            notes.append("  scripts: " + ", ".join("%s=%s" % (k, v) for k, v in sorted(scripts.items()))[:300])
    if os.path.isfile(os.path.join(root, "app", "build.gradle.kts")) or \
            os.path.isfile(os.path.join(root, "build.gradle.kts")):
        gradle = ""
        try:
            with open(os.path.join(root, "build.gradle.kts"), encoding="utf-8", errors="ignore") as fh:
                gradle = fh.read()
        except OSError:
            pass
        agp = re.search(r'com\.android\.application"?\)?\s*version\s*"([^"]+)"', gradle)
        kotlin = re.search(r'kotlin\.android"?\)?\s*version\s*"([^"]+)"', gradle)
        notes.append("Android — Kotlin + Gradle")
        if agp:
            notes.append("  AGP: " + agp.group(1))
        if kotlin:
            notes.append("  Kotlin: " + kotlin.group(1))
        if os.path.isfile(os.path.join(root, "gradle", "wrapper", "gradle-wrapper.properties")):
            try:
                with open(os.path.join(root, "gradle", "wrapper", "gradle-wrapper.properties")) as fh:
                    m = re.search(r"gradle-([0-9.]+)-bin", fh.read())
                if m:
                    notes.append("  Gradle: " + m.group(1))
            except OSError:
                pass
        if os.path.isdir(os.path.join(root, "app", "src", "main", "assets", "www")):
            notes.append("  bundled assets/www (WebViewAssetLoader origin https://appassets.androidplatform.net/assets/www/)")
    if os.path.isfile(os.path.join(root, "requirements.txt")):
        try:
            with open(os.path.join(root, "requirements.txt"), encoding="utf-8", errors="ignore") as fh:
                reqs = [ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")]
            notes.append("Python — requirements.txt: " + ", ".join(reqs)[:300])
        except OSError:
            notes.append("Python — requirements.txt")
    if not notes:
        notes.append("Static/unknown — inspect the file tree below")
    return notes


def detect_entrypoints(root):
    out = []
    for cand in ("index.html", "artgen.run.json", "package.json", "vite.config.js",
                 "vite.config.ts", "requirements.txt", "app.py", "main.py", "cli.py",
                 "README.md", "SPEC.md", "UPDATE_PLAN.md",
                 "app/src/main/AndroidManifest.xml",
                 "app/src/main/java/com/artgen/app/MainActivity.kt"):
        if os.path.isfile(os.path.join(root, cand)):
            out.append(cand)
    if os.path.isdir(os.path.join(root, "src")):
        for name in sorted(os.listdir(os.path.join(root, "src")))[:8]:
            rel = "src/" + name
            if os.path.isfile(os.path.join(root, rel)):
                out.append(rel)
    return out


def qa_summary(root, task_type):
    if task_type in ("android_apk", "web_to_apk"):
        log = ""
        for cand in ("android_build.log", os.path.join("/tmp", "%s_android_build.log" % os.path.basename(root))):
            if os.path.isfile(cand):
                try:
                    with open(cand, encoding="utf-8", errors="ignore") as fh:
                        log = fh.read()
                    break
                except OSError:
                    pass
        out = ["Gradle gate: `./gradlew testDebugUnitTest assembleDebug`"]
        if "BUILD SUCCESSFUL" in log:
            out.append("last result: BUILD SUCCESSFUL")
        m = re.search(r"APK: (\S+) \((\d+) bytes\)", log)
        if m:
            out.append("apk: %s (%s bytes)" % (m.group(1), m.group(2)))
        return out

    report = read_json(os.path.join(root, "qa_report.json"))
    if not report:
        return ["no qa_report.json available"]
    out = ["Playwright desktop + mobile: %s" % ("PASS" if report.get("ok") else "FAIL")]
    for key in ("desktop", "mobile"):
        v = report.get(key) or {}
        out.append("  %s: http=%s console_errors=%s page_errors=%s text=%s canvas=%s" % (
            key, v.get("http_status"), len(v.get("console_errors") or []),
            len(v.get("page_errors") or []), v.get("text_length"), bool(v.get("canvas"))))
    return out


def previous_changelog(root, limit=12):
    path = os.path.join(root, "CONTEXT.md")
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
    except OSError:
        return []
    m = re.search(r"^## Changelog\s*$(.*)\Z", text, re.M | re.S)
    if not m:
        return []
    entries = [ln.strip() for ln in m.group(1).splitlines() if ln.strip().startswith("- ")]
    return entries[:limit]


def main(argv):
    if len(argv) < 5:
        print("usage: context_md.py <work_dir> <project> <task_type> <brief> [incremental]", file=sys.stderr)
        return 2
    root = argv[1]
    project = argv[2]
    task_type = argv[3]
    brief = (argv[4] or "").strip()
    incremental = len(argv) > 5 and str(argv[5]).strip() not in ("", "0", "false")

    old_entries = previous_changelog(root)
    files = walk_files(root)
    stack = detect_stack(root)
    entries = detect_entrypoints(root)
    qa = qa_summary(root, task_type)
    run = read_json(os.path.join(root, "artgen.run.json"))
    run_summary = json.dumps(run, separators=(",", ":"))[:400] if run else "none"

    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    kind = "incremental update" if incremental else "initial build"
    brief_short = (brief[:200] + "...") if len(brief) > 200 else brief
    brief_short = brief_short.replace("\n", " ").replace("\r", " ")
    new_entry = "- %s — %s (%s): %s" % (stamp, kind, task_type, brief_short)

    lines = []
    lines.append("# CONTEXT — %s" % project)
    lines.append("")
    lines.append("Project memory for incremental upgrades. Read this before changing")
    lines.append("anything: preserve what works, then apply the smallest targeted delta.")
    lines.append("")
    lines.append("| | |")
    lines.append("|---|---|")
    lines.append("| Project | `%s` |" % project)
    lines.append("| Task type | `%s` |" % task_type)
    lines.append("| Last build | %s (%s) |" % (stamp, kind))
    lines.append("| Archive | Drive `web_builds/%s.tar.gz` |" % project)
    lines.append("")
    lines.append("## Stack")
    for note in stack:
        lines.append("- " + note)
    lines.append("")
    lines.append("## Entrypoints")
    if entries:
        for e in entries:
            lines.append("- `%s`" % e)
    else:
        lines.append("- (none detected)")
    lines.append("")
    lines.append("## Preview contract")
    lines.append("- `artgen.run.json`: `%s`" % run_summary)
    lines.append("")
    lines.append("## File map")
    for rel, size, count in files[:40]:
        extra = " (%d lines)" % count if count else ""
        lines.append("- `%s` — %d B%s" % (rel, size, extra))
    if len(files) > 40:
        lines.append("- ... %d more files" % (len(files) - 40))
    lines.append("")
    lines.append("## Last QA gate")
    for note in qa:
        lines.append("- " + note)
    lines.append("")
    lines.append("## Changelog")
    lines.append(new_entry)
    for old in old_entries:
        if old != new_entry:
            lines.append(old)
    lines.append("")
    lines.append("## Rules for the next upgrade")
    lines.append("- Keep the existing app name, visual identity and working features.")
    lines.append("- Change only what the new brief asks for; do not rewrite unrelated files.")
    lines.append("- Re-run the same QA gate and update this file before packing.")
    lines.append("")

    out_path = os.path.join(root, "CONTEXT.md")
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print("CONTEXT.md written: %s (%d bytes)" % (out_path, os.path.getsize(out_path)))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except Exception as exc:  # never break a verified build over memory notes
        print("context_md.py warning: %s" % exc, file=sys.stderr)
        sys.exit(0)
