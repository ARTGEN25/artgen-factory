#!/usr/bin/env python3
"""_shared/learn.py — turn a QA repair into generic, deduped lessons.

The self-improving loop must never pollute agent memory with project names,
paths, or secrets. This helper classifies the *shape* of a failure and writes
one short, reusable line per lesson.

    python3 _shared/learn.py --qa-report /tmp/product_work/app/qa_report.json \
        --build-log /tmp/product_work/app/build.log --task-type web_3d \
        --code ERR_QA --stage repair --out /tmp/artgen_lessons.md

Every new lesson is tagged `[type:<task_type>] [code:<code>]` so
`_shared/learn_select.py` can rank relevant lessons instead of blindly taking
the oldest bytes of the memory file.

Exit code is always 0: a learning hiccup must never fail a build.
"""

import argparse
import json
import os
import re
import sys

# (regex, lesson) — the first match wins; lessons are generic by construction.
SIGNATURES = [
    (r"blocked request|allowedhosts|host header",
     "**Tunnel/dev-server host is rejected** → the dev server trusts only localhost → add the tunnel host to `allowedHosts` (or serve a built `dist/` for QA)."),
    (r"webgl|context creation failed|getcontext\(.webgl",
     "**3D scene renders blank in headless QA** → WebGL context is unavailable → probe the context in-page and render a styled fallback instead of throwing."),
    (r"eaddrinuse|address already in use",
     "**Server start fails with the port already bound** → a previous process is still alive → stop the old server before boot and verify the port is free."),
    (r"econnrefused|connection refused",
     "**QA cannot reach the app** → the server is not listening on the expected host/port → bind `127.0.0.1` on the declared port and wait for a real HTTP 200."),
    (r"cannot find module|err_module_not_found|no module named",
     "**Runtime import fails after install** → a dependency is missing from the manifest → declare it in `package.json`/`requirements.txt` and reinstall from a clean tree."),
    (r"npm err!|eresolve|peer dep",
     "**Dependency install fails in CI** → lockfile/manifest drift → commit the lockfile, avoid `--force`, and pin majors."),
    (r"error ts\d+|tsc\b.*error",
     "**Typecheck fails the QA gate** → unresolved types or strictness errors → fix types in the builder stage, not by disabling strict mode."),
    (r"failed to load resource|404 \(not found\)|net::err_aborted",
     "**Assets 404 after unpacking** → absolute paths break under a sub-path host → build with a relative base and load assets relative to `index.html`."),
    (r"text_length.{0,4}(0|1?\d)\b|no visible text|empty body",
     "**QA sees an empty page** → the app rendered nothing or an error shell → assert a DOM landmark and real copy, not just HTTP 200."),
    (r"gradle|agp|android sdk|compileSdk",
     "**Android build fails in CI** → toolchain/SDK drift → pin Gradle/AGP/Kotlin/compileSdk levels and cache `~/.gradle`."),
    (r"timeout|timed out",
     "**A pipeline step hangs until timeout** → an unbounded network/wait loop → time-box it and degrade gracefully with a fallback artifact."),
]

VIDEO_SIGNATURES = [
    (r"assemble_fail|ffmpeg|x264|xfade|concat",
     "**FFmpeg assembly fails** → a segment/codec or transition filter rejected the graph → validate every scene source and keep the plain concat fallback."),
    (r"tts failed|edge.?tts|voice\.mp3|words\.json",
     "**Narration/TTS step fails** → network or voice synthesis returned no audio → retry bounded three times and never render an uncaptioned silent reel."),
    (r"tsc|typecheck|remotion|tsx",
     "**Remotion typecheck fails** → authored TSX or template drift broke compilation → restore the pristine template source before rendering."),
    (r"storyboard_fallback|storyboard_warn|invalid.*storyboard",
     "**Agent storyboard invalid** → schema or scene text broke validation → validate storyboard.json and synthesize a deterministic fallback from the topic."),
    (r"hf_visuals|kaggle_visuals|asset_sourcing|procedural_fallback",
     "**Visual route degrades to fallback** → GPU/web-AI tier was unavailable or returned an invalid asset → keep the bounded chain cache → web-AI → HF → Kaggle → stock → procedural."),
]

VIDEO_DEFAULT_LESSON = ("**Video build needed a correction** → the first storyboard/render pass missed a check → "
                        "validate the storyboard schema, voice timings, and visual route before the final render.")

CODE_LESSONS = {
    "ERR_RATE_LIMIT": "**Agent stage fails on a rate limit** → primary model quota exhausted → retry with backoff and a secondary model before giving up.",
    "ERR_AUTH": "**Agent stage fails with auth** → token missing/expired in the runner env → fail fast with a clear message; never retry an auth error.",
    "ERR_DEPS": "**Stage fails while installing dependencies** → registry/lockfile problem → pin versions, commit the lockfile, and retry once.",
    "ERR_BUILD": "**Stage fails to build** → the plan and the code disagree → make the architect name the exact start/build command and have the builder honour it.",
    "ERR_QA": "**QA gate fails after the build succeeded** → runtime behaviour differs from the plan → feed the QA report (not the build log) into the repair prompt.",
    "ERR_GPU_QUOTA": "**GPU route is unavailable** → quota or queue exhaustion → time-box the GPU call and fall back to a deterministic local renderer.",
    "ERR_TIMEOUT": "**Stage exceeds its budget** → scope is too large for one pass → split the deliverable and make the plan executable in the time budget.",
    "ERR_DRIVE": "**Drive read/write fails** → folder/id mismatch or transient 5xx → verify the subfolder allow-list, then retry with bounded backoff.",
}


def load_json(path):
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            return json.load(fh)
    except Exception:
        return {}


def qa_signals(report):
    """Flatten the qa_report into one lowercase string of signals."""
    if not isinstance(report, dict):
        return ""
    parts = []
    for key in ("errors", "console_errors", "page_errors"):
        for item in report.get(key) or []:
            parts.append(str(item))
    for side in ("desktop", "mobile"):
        block = report.get(side) or {}
        for key in ("errors", "console_errors", "page_errors"):
            for item in block.get(key) or []:
                parts.append(str(item))
        parts.append("http_status=%s" % block.get("http_status"))
        parts.append("text_length=%s" % block.get("text_length"))
        canvas = block.get("canvas")
        if isinstance(canvas, dict):
            parts.append("canvas=%s" % json.dumps(canvas)[:200])
        elif canvas is not None:
            parts.append("canvas=%s" % canvas)
    return " ".join(parts).lower()


def build_signals(path, tail=120):
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            lines = fh.readlines()
        return "".join(lines[-tail:]).lower()
    except Exception:
        return ""


def pick_lessons(text, code, domain="builder"):
    out = []
    signatures = VIDEO_SIGNATURES if domain == "video" else SIGNATURES
    for pattern, lesson in signatures:
        if re.search(pattern, text, re.IGNORECASE):
            out.append(lesson)
            if len(out) >= 3:
                break
    if code and code in CODE_LESSONS and CODE_LESSONS[code] not in out:
        out.append(CODE_LESSONS[code])
    if not out:
        if domain == "video":
            out.append(VIDEO_DEFAULT_LESSON)
        else:
            out.append("**QA repair was required** → the first implementation missed the verification plan → make the architect's verification plan executable and have QA run it verbatim.")
    return out


def existing(out_path):
    try:
        with open(out_path, encoding="utf-8") as fh:
            return set(line.strip() for line in fh if line.strip())
    except Exception:
        return set()


def write_lessons(path, lessons):
    seen = existing(path)
    new = [x for x in lessons if x.strip() and x.strip() not in seen]
    if not new:
        print("LEARN: nothing new")
        return 0
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for line in new:
            fh.write(line.rstrip() + "\n")
    print("LEARN: added %d lesson(s)" % len(new))
    return len(new)


def _tag_value(raw, default):
    clean = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw or "").strip()).strip("_")
    return clean[:32] or default


def _video_tag_value(raw, default):
    clean = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(raw or "").strip()).strip("_")
    return clean[:40] or default


def tag_lessons(lessons, task_type, code, domain="builder", tags=None):
    ttag = _tag_value(task_type, "generic")
    ctag = _tag_value(str(code or "").upper(), "NONE")
    if domain != "video":
        return ["[type:%s] [code:%s] %s" % (ttag, ctag, lesson) for lesson in lessons]
    tags = tags or {}
    head = [
        "[domain:video]",
        "[type:%s]" % ttag,
        "[code:%s]" % ctag,
        "[format:%s]" % _video_tag_value(tags.get("format"), "9:16"),
        "[style:%s]" % _video_tag_value(tags.get("style"), "cinematic"),
        "[route:%s]" % _video_tag_value(tags.get("route"), "UNKNOWN"),
        "[caption:%s]" % _video_tag_value(tags.get("caption"), "burned_karaoke"),
        "[pacing:%s]" % _video_tag_value(tags.get("pacing"), "hook_first"),
    ]
    mistake = _video_tag_value(tags.get("mistake"), "")
    if mistake:
        head.append("[mistake:%s]" % mistake)
    prefix = " ".join(head)
    return ["%s %s" % (prefix, lesson) for lesson in lessons]


def main(argv=None):
    ap = argparse.ArgumentParser(description="generic QA lessons")
    ap.add_argument("--domain", choices=["builder", "video"], default="builder",
                    help="lesson domain: builder (default) or video")
    ap.add_argument("--qa-report", default="")
    ap.add_argument("--build-log", default="")
    ap.add_argument("--task-type", default="generic")
    ap.add_argument("--code", default="")
    ap.add_argument("--stage", default="repair")
    ap.add_argument("--out", default="/tmp/artgen_lessons.md")
    # Video-domain context tags (ignored by the builder domain).
    ap.add_argument("--format", "--aspect", dest="format", default="")
    ap.add_argument("--style", default="")
    ap.add_argument("--route", "--gpu-route", dest="route", default="")
    ap.add_argument("--caption", default="")
    ap.add_argument("--pacing", default="")
    ap.add_argument("--mistake", default="")
    args = ap.parse_args(argv)

    text = " ".join(filter(None, [
        qa_signals(load_json(args.qa_report)),
        build_signals(args.build_log),
    ]))
    code = args.code.strip().upper()
    lessons = pick_lessons(text, code, args.domain)
    tags = {
        "format": args.format,
        "style": args.style,
        "route": args.route,
        "caption": args.caption,
        "pacing": args.pacing,
        "mistake": args.mistake,
    }
    write_lessons(args.out, tag_lessons(lessons, args.task_type, code,
                                        domain=args.domain, tags=tags))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # never fail a build for a lesson
        print("LEARN: skipped (%s)" % str(exc)[:120])
        sys.exit(0)
